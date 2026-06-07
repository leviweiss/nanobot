/**
 * WhatsApp client wrapper using Baileys.
 * Based on OpenClaw's working implementation.
 */

/* eslint-disable @typescript-eslint/no-explicit-any */
import makeWASocket, {
  DisconnectReason,
  useMultiFileAuthState,
  fetchLatestBaileysVersion,
  makeCacheableSignalKeyStore,
  downloadMediaMessage,
  extractMessageContent as baileysExtractMessageContent,
} from '@whiskeysockets/baileys';

import { Boom } from '@hapi/boom';
import qrcode from 'qrcode-terminal';
import pino from 'pino';
import { readFile, writeFile, mkdir } from 'fs/promises';
import { join, basename, resolve, sep } from 'path';
import { randomBytes } from 'crypto';

const VERSION = '0.1.0';

export interface InboundMessage {
  id: string;
  sender: string;
  pn: string;
  participant: string;
  participantPn: string;
  fromMe: boolean;
  content: string;
  timestamp: number;
  isGroup: boolean;
  wasMentioned?: boolean;
  media?: string[];
}

export interface WhatsAppClientOptions {
  authDir: string;
  allowFromMeIn?: string[];
  allowedInboundChats?: string[];
  onMessage: (msg: InboundMessage) => void;
  onQR: (qr: string) => void;
  onStatus: (status: string) => void;
}

export class WhatsAppClient {
  private sock: any = null;
  private options: WhatsAppClientOptions;
  private reconnecting = false;
  private allowFromMeIn: Set<string>;
  private allowedInboundChats: Set<string>;
  private outboundMessageIds: Set<string> = new Set();
  private outboundMessageOrder: string[] = [];

  constructor(options: WhatsAppClientOptions) {
    this.options = options;
    this.allowFromMeIn = new Set(options.allowFromMeIn || []);
    this.allowedInboundChats = new Set(options.allowedInboundChats || []);
  }

  private normalizeJid(jid: string | undefined | null): string {
    return (jid || '').split(':')[0];
  }

  private preview(text: string | null | undefined, limit = 160): string {
    const normalized = (text || '').replace(/\s+/g, ' ').trim();
    if (normalized.length <= limit) return normalized;
    return `${normalized.slice(0, Math.max(0, limit - 1))}…`;
  }

  private chatIsAllowed(jid: string): boolean {
    if (this.allowedInboundChats.size === 0) return true;
    const normalized = this.normalizeJid(jid);
    return this.allowedInboundChats.has(jid) || this.allowedInboundChats.has(normalized);
  }

  private wasMentioned(msg: any): boolean {
    if (!msg?.key?.remoteJid?.endsWith('@g.us')) return false;

    const candidates = [
      msg?.message?.extendedTextMessage?.contextInfo?.mentionedJid,
      msg?.message?.imageMessage?.contextInfo?.mentionedJid,
      msg?.message?.videoMessage?.contextInfo?.mentionedJid,
      msg?.message?.documentMessage?.contextInfo?.mentionedJid,
      msg?.message?.audioMessage?.contextInfo?.mentionedJid,
    ];
    const mentioned = candidates.flatMap((items) => (Array.isArray(items) ? items : []));
    if (mentioned.length === 0) return false;

    const selfIds = new Set(
      [this.sock?.user?.id, this.sock?.user?.lid, this.sock?.user?.jid]
        .map((jid) => this.normalizeJid(jid))
        .filter(Boolean),
    );
    return mentioned.some((jid: string) => selfIds.has(this.normalizeJid(jid)));
  }

  async connect(): Promise<void> {
    const logger = pino({ level: 'silent' });
    const { state, saveCreds } = await useMultiFileAuthState(this.options.authDir);
    const { version } = await fetchLatestBaileysVersion();

    console.log(`Using Baileys version: ${version.join('.')}`);

    // Create socket following OpenClaw's pattern
    this.sock = makeWASocket({
      auth: {
        creds: state.creds,
        keys: makeCacheableSignalKeyStore(state.keys, logger),
      },
      version,
      logger,
      printQRInTerminal: false,
      browser: ['nanobot', 'cli', VERSION],
      syncFullHistory: false,
      markOnlineOnConnect: false,
    });

    // Handle WebSocket errors
    if (this.sock.ws && typeof this.sock.ws.on === 'function') {
      this.sock.ws.on('error', (err: Error) => {
        console.error('WebSocket error:', err.message);
      });
    }

    // Handle connection updates
    this.sock.ev.on('connection.update', async (update: any) => {
      const { connection, lastDisconnect, qr } = update;

      if (qr) {
        // Display QR code in terminal
        console.log('\n📱 Scan this QR code with WhatsApp (Linked Devices):\n');
        qrcode.generate(qr, { small: true });
        this.options.onQR(qr);
      }

      if (connection === 'close') {
        const statusCode = (lastDisconnect?.error as Boom)?.output?.statusCode;
        const shouldReconnect = statusCode !== DisconnectReason.loggedOut;

        console.log(`Connection closed. Status: ${statusCode}, Will reconnect: ${shouldReconnect}`);
        this.options.onStatus('disconnected');

        if (shouldReconnect && !this.reconnecting) {
          this.reconnecting = true;
          console.log('Reconnecting in 5 seconds...');
          setTimeout(() => {
            this.reconnecting = false;
            this.connect();
          }, 5000);
        }
      } else if (connection === 'open') {
        console.log('✅ Connected to WhatsApp');
        this.options.onStatus('connected');
      }
    });

    // Save credentials on update
    this.sock.ev.on('creds.update', saveCreds);

    // Handle incoming messages
    this.sock.ev.on('messages.upsert', async ({ messages, type }: { messages: any[]; type: string }) => {
      if (type !== 'notify') {
        console.log(`📥 Ignored WhatsApp messages.upsert type=${type} count=${messages.length}`);
        return;
      }

      for (const msg of messages) {
        const messageId = msg.key.id || '';
        const remoteJid = msg.key.remoteJid || '';
        const isGroup = remoteJid.endsWith('@g.us') || false;
        const participant = msg.key.participant || '';
        const fromMe = Boolean(msg.key.fromMe);

        if (!this.chatIsAllowed(remoteJid)) {
          continue;
        }

        console.log(
          `📥 WhatsApp inbound candidate id=${messageId || '(empty)'} remote=${remoteJid || '(empty)'} ` +
          `participant=${participant || '(empty)'} fromMe=${fromMe} isGroup=${isGroup}`,
        );

        if (messageId && this.outboundMessageIds.has(messageId)) {
          console.log(`📥 Dropping WhatsApp inbound id=${messageId} reason=outbound-echo`);
          continue;
        }
        if (msg.key.fromMe && (!isGroup || !this.allowFromMeIn.has(remoteJid))) {
          console.log(`📥 Dropping WhatsApp inbound id=${messageId || '(empty)'} reason=from-me-not-allowed remote=${remoteJid || '(empty)'}`);
          continue;
        }
        if (msg.key.remoteJid === 'status@broadcast') {
          console.log(`📥 Dropping WhatsApp inbound id=${messageId || '(empty)'} reason=status-broadcast`);
          continue;
        }

        const unwrapped = baileysExtractMessageContent(msg.message);
        if (!unwrapped) {
          console.log(`📥 Dropping WhatsApp inbound id=${messageId || '(empty)'} reason=no-content`);
          continue;
        }

        const content = this.getTextContent(unwrapped);
        let fallbackContent: string | null = null;
        const mediaPaths: string[] = [];

        if (unwrapped.imageMessage) {
          fallbackContent = '[Image]';
          const path = await this.downloadMedia(msg, unwrapped.imageMessage.mimetype ?? undefined);
          if (path) mediaPaths.push(path);
        } else if (unwrapped.documentMessage) {
          fallbackContent = '[Document]';
          const path = await this.downloadMedia(msg, unwrapped.documentMessage.mimetype ?? undefined,
            unwrapped.documentMessage.fileName ?? undefined);
          if (path) mediaPaths.push(path);
        } else if (unwrapped.videoMessage) {
          fallbackContent = '[Video]';
          const path = await this.downloadMedia(msg, unwrapped.videoMessage.mimetype ?? undefined);
          if (path) mediaPaths.push(path);
        } else if (unwrapped.audioMessage) {
          fallbackContent = '[Voice Message]';
          const path = await this.downloadMedia(msg, unwrapped.audioMessage.mimetype ?? undefined);
          if (path) mediaPaths.push(path);
        }

        const finalContent = content || (mediaPaths.length === 0 ? fallbackContent : '') || '';
        if (!finalContent && mediaPaths.length === 0) {
          console.log(`📥 Dropping WhatsApp inbound id=${messageId || '(empty)'} reason=empty-content-no-media`);
          continue;
        }

        const wasMentioned = this.wasMentioned(msg);

        console.log(
          `📥 Forwarding WhatsApp inbound id=${messageId || '(empty)'} remote=${remoteJid || '(empty)'} ` +
          `participant=${participant || '(empty)'} media=${mediaPaths.length} mentioned=${wasMentioned} ` +
          `content=${JSON.stringify(this.preview(finalContent))}`,
        );

        this.options.onMessage({
          id: msg.key.id || '',
          sender: msg.key.remoteJid || '',
          pn: msg.key.remoteJidAlt || '',
          participant: msg.key.participant || (msg.key.fromMe && isGroup ? this.sock?.user?.lid || this.sock?.user?.id || '' : ''),
          participantPn: msg.key.participantAlt || '',
          fromMe: Boolean(msg.key.fromMe),
          content: finalContent,
          timestamp: msg.messageTimestamp as number,
          isGroup,
          ...(isGroup ? { wasMentioned } : {}),
          ...(mediaPaths.length > 0 ? { media: mediaPaths } : {}),
        });
      }
    });
  }

  private async downloadMedia(msg: any, mimetype?: string, fileName?: string): Promise<string | null> {
    try {
      const mediaDir = join(this.options.authDir, '..', 'media');
      await mkdir(mediaDir, { recursive: true });

      const buffer = await downloadMediaMessage(msg, 'buffer', {}) as Buffer;

      let outFilename: string;
      if (fileName) {
        const safeName = basename(fileName).replace(/[^a-zA-Z0-9._-]/g, '_');
        outFilename = `wa_${Date.now()}_${randomBytes(4).toString('hex')}_${safeName}`;
      } else {
        const mime = mimetype || 'application/octet-stream';
        const ext = '.' + (mime.split('/').pop()?.split(';')[0] || 'bin');
        outFilename = `wa_${Date.now()}_${randomBytes(4).toString('hex')}${ext}`;
      }

      const filepath = resolve(mediaDir, outFilename);
      if (!filepath.startsWith(resolve(mediaDir) + sep)) {
        throw new Error(`Path traversal blocked: ${outFilename}`);
      }
      await writeFile(filepath, buffer);

      return filepath;
    } catch (err) {
      console.error('Failed to download media:', err);
      return null;
    }
  }

  private getTextContent(message: any): string | null {
    // Text message
    if (message.conversation) {
      return message.conversation;
    }

    // Extended text (reply, link preview)
    if (message.extendedTextMessage?.text) {
      return message.extendedTextMessage.text;
    }

    // Image with optional caption
    if (message.imageMessage) {
      return message.imageMessage.caption || '';
    }

    // Video with optional caption
    if (message.videoMessage) {
      return message.videoMessage.caption || '';
    }

    // Document with optional caption
    if (message.documentMessage) {
      return message.documentMessage.caption || '';
    }

    // Voice/Audio message
    if (message.audioMessage) {
      return `[Voice Message]`;
    }

    return null;
  }

  private rememberOutboundMessageId(messageId: string): void {
    if (!messageId || this.outboundMessageIds.has(messageId)) return;
    this.outboundMessageIds.add(messageId);
    this.outboundMessageOrder.push(messageId);
    while (this.outboundMessageOrder.length > 1000) {
      const oldId = this.outboundMessageOrder.shift();
      if (oldId) this.outboundMessageIds.delete(oldId);
    }
  }

  async sendMessage(to: string, text: string): Promise<void> {
    if (!this.sock) {
      throw new Error('Not connected');
    }

    const result = await this.sock.sendMessage(to, { text });
    const messageId = result?.key?.id || '(unknown)';
    this.rememberOutboundMessageId(result?.key?.id || '');
    console.log(`📤 Sent WhatsApp message to ${to} id=${messageId} text=${JSON.stringify(text)}`);
  }

  async sendMedia(
    to: string,
    filePath: string,
    mimetype: string,
    caption?: string,
    fileName?: string,
  ): Promise<void> {
    if (!this.sock) {
      throw new Error('Not connected');
    }

    const buffer = await readFile(filePath);
    const category = mimetype.split('/')[0];

    if (category === 'image') {
      const result = await this.sock.sendMessage(to, { image: buffer, caption: caption || undefined, mimetype });
      this.rememberOutboundMessageId(result?.key?.id || '');
      console.log(`📤 Sent WhatsApp image to ${to} id=${result?.key?.id || '(unknown)'} file=${filePath}`);
    } else if (category === 'video') {
      const result = await this.sock.sendMessage(to, { video: buffer, caption: caption || undefined, mimetype });
      this.rememberOutboundMessageId(result?.key?.id || '');
      console.log(`📤 Sent WhatsApp video to ${to} id=${result?.key?.id || '(unknown)'} file=${filePath}`);
    } else if (category === 'audio') {
      const result = await this.sock.sendMessage(to, { audio: buffer, mimetype });
      this.rememberOutboundMessageId(result?.key?.id || '');
      console.log(`📤 Sent WhatsApp audio to ${to} id=${result?.key?.id || '(unknown)'} file=${filePath}`);
    } else {
      const name = fileName || basename(filePath);
      const result = await this.sock.sendMessage(to, { document: buffer, mimetype, fileName: name });
      this.rememberOutboundMessageId(result?.key?.id || '');
      console.log(`📤 Sent WhatsApp document to ${to} id=${result?.key?.id || '(unknown)'} file=${filePath}`);
    }
  }

  async disconnect(): Promise<void> {
    if (this.sock) {
      this.sock.end(undefined);
      this.sock = null;
    }
  }
}
