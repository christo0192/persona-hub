/**
 * A small zip writer for the workbook files: one entry at a time, each compressed in full with the
 * browser's own CompressionStream("deflate-raw") (stored uncompressed where that is missing), then
 * written with a complete local header (no data descriptors) and, at the end, the central
 * directory. No ZIP64: a part never comes near 4 GB.
 */

const CRC_TABLE = (() => {
  const t = new Uint32Array(256);
  for (let n = 0; n < 256; n++) {
    let c = n;
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1;
    t[n] = c >>> 0;
  }
  return t;
})();

/** CRC-32 of `bytes`, continuing from `prev` (the CRC of the bytes before them). */
export function crc32(bytes: Uint8Array, prev = 0): number {
  let c = (prev ^ 0xffffffff) >>> 0;
  for (let i = 0; i < bytes.length; i++) c = CRC_TABLE[(c ^ bytes[i]!) & 0xff]! ^ (c >>> 8);
  return (c ^ 0xffffffff) >>> 0;
}

/** True when this browser can deflate (CompressionStream with the raw format). */
export function canDeflate(): boolean {
  try {
    if (typeof CompressionStream !== "function") return false;
    new CompressionStream("deflate-raw");
    return true;
  } catch {
    return false;
  }
}

async function readAll(stream: ReadableStream<Uint8Array>): Promise<Uint8Array[]> {
  const out: Uint8Array[] = [];
  const reader = stream.getReader();
  for (;;) {
    const { done, value } = await reader.read();
    if (done) return out;
    if (value?.length) out.push(value);
  }
}

function concat(parts: Uint8Array[]): Uint8Array {
  const n = parts.reduce((s, p) => s + p.length, 0);
  const out = new Uint8Array(n);
  let at = 0;
  for (const p of parts) {
    out.set(p, at);
    at += p.length;
  }
  return out;
}

/** The same fixed time stamp on every entry (1 Jan 2026, 00:00): the file's date is in the workbook. */
const DOS_TIME = 0;
const DOS_DATE = ((2026 - 1980) << 9) | (1 << 5) | 1;

interface Entry {
  name: Uint8Array;
  method: 0 | 8;
  crc: number;
  size: number;
  csize: number;
  offset: number;
}

export type ChunkSource = Iterable<Uint8Array> | AsyncIterable<Uint8Array>;

export class ZipWriter {
  private readonly parts: Uint8Array[] = [];
  private readonly entries: Entry[] = [];
  private offset = 0;
  private readonly compress: boolean;
  private readonly names = new Set<string>();

  constructor(opts: { compress?: boolean } = {}) {
    this.compress = opts.compress ?? canDeflate();
  }

  /** Adds one entry; its chunks are read once, in order. */
  async add(name: string, chunks: ChunkSource): Promise<void> {
    if (!/^[A-Za-z0-9_[\]-][A-Za-z0-9_./[\]-]*$/.test(name) || name.split("/").includes("..")) throw new Error(`bad zip entry name: ${name}`);
    if (this.names.has(name)) throw new Error(`duplicate zip entry name: ${name}`);
    this.names.add(name);
    let crc = 0;
    let size = 0;
    let data: Uint8Array[];
    let method: 0 | 8 = 0;
    if (this.compress) {
      const cs = new CompressionStream("deflate-raw");
      const out = readAll(cs.readable);
      const writer = cs.writable.getWriter();
      try {
        for await (const c of chunks) {
          crc = crc32(c, crc);
          size += c.length;
          await writer.write(c);
        }
        await writer.close();
      } catch (e) {
        await writer.abort(e).catch(() => undefined);
        await out.catch(() => undefined);
        throw e;
      }
      data = await out;
      method = 8;
    } else {
      data = [];
      for await (const c of chunks) {
        crc = crc32(c, crc);
        size += c.length;
        data.push(c);
      }
    }
    const csize = data.reduce((s, p) => s + p.length, 0);
    const nameBytes = new TextEncoder().encode(name);
    const header = new Uint8Array(30 + nameBytes.length);
    const v = new DataView(header.buffer);
    v.setUint32(0, 0x04034b50, true);
    v.setUint16(4, 20, true);
    v.setUint16(6, 0, true);
    v.setUint16(8, method, true);
    v.setUint16(10, DOS_TIME, true);
    v.setUint16(12, DOS_DATE, true);
    v.setUint32(14, crc, true);
    v.setUint32(18, csize, true);
    v.setUint32(22, size, true);
    v.setUint16(26, nameBytes.length, true);
    v.setUint16(28, 0, true);
    header.set(nameBytes, 30);
    this.entries.push({ name: nameBytes, method, crc, size, csize, offset: this.offset });
    this.parts.push(header, ...data);
    this.offset += header.length + csize;
  }

  /** The whole file as byte parts (the local entries, the central directory, its end record). */
  finish(): Uint8Array[] {
    const dir: Uint8Array[] = [];
    let dirSize = 0;
    for (const e of this.entries) {
      const h = new Uint8Array(46 + e.name.length);
      const v = new DataView(h.buffer);
      v.setUint32(0, 0x02014b50, true);
      v.setUint16(4, 20, true);
      v.setUint16(6, 20, true);
      v.setUint16(8, 0, true);
      v.setUint16(10, e.method, true);
      v.setUint16(12, DOS_TIME, true);
      v.setUint16(14, DOS_DATE, true);
      v.setUint32(16, e.crc, true);
      v.setUint32(20, e.csize, true);
      v.setUint32(24, e.size, true);
      v.setUint16(28, e.name.length, true);
      v.setUint16(30, 0, true);
      v.setUint16(32, 0, true);
      v.setUint16(34, 0, true);
      v.setUint16(36, 0, true);
      v.setUint32(38, 0, true);
      v.setUint32(42, e.offset, true);
      h.set(e.name, 46);
      dir.push(h);
      dirSize += h.length;
    }
    const end = new Uint8Array(22);
    const v = new DataView(end.buffer);
    v.setUint32(0, 0x06054b50, true);
    v.setUint16(8, this.entries.length, true);
    v.setUint16(10, this.entries.length, true);
    v.setUint32(12, dirSize, true);
    v.setUint32(16, this.offset, true);
    return [...this.parts, ...dir, end];
  }
}

/** All parts in one array (tests and small files). */
export function joinParts(parts: Uint8Array[]): Uint8Array {
  return concat(parts);
}
