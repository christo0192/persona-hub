// Checked with Node's own zlib (an inflater the writer does not use), so this file is typed with
// the Node settings (tsconfig.node.json), like the other tests that read files.
import { inflateRawSync } from "node:zlib";
import { afterEach, describe, expect, it, vi } from "vitest";
import { zipEntries } from "../../test/xlsxRead";
import { canDeflate, crc32, joinParts, ZipWriter } from "./zip";

const enc = (s: string) => new TextEncoder().encode(s);

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("crc32", () => {
  it("matches the known check values", () => {
    expect(crc32(new Uint8Array())).toBe(0);
    expect(crc32(enc("123456789")).toString(16)).toBe("cbf43926");
    expect(crc32(enc("The quick brown fox jumps over the lazy dog")).toString(16)).toBe("414fa339");
  });

  it("continues across chunks", () => {
    expect(crc32(enc("56789"), crc32(enc("1234")))).toBe(crc32(enc("123456789")));
  });
});

async function twoParts(compress?: boolean) {
  const zip = new ZipWriter(compress == null ? {} : { compress });
  const big = "row,".repeat(20_000);
  await zip.add("a/first.xml", [enc("<a>"), enc("hello"), enc("</a>")]);
  await zip.add("second.txt", (async function* () {
    yield enc(big);
    yield enc("end");
  })());
  return { bytes: joinParts(zip.finish()), big };
}

describe("ZipWriter", () => {
  it("writes entries Node's zlib reads back, with their CRC and sizes", async () => {
    expect(canDeflate()).toBe(true);
    const { bytes, big } = await twoParts();
    const entries = zipEntries(bytes);
    expect(entries.map((e) => e.name)).toEqual(["a/first.xml", "second.txt"]);
    const texts = entries.map((e) => inflateRawSync(e.data).toString("utf-8"));
    expect(texts).toEqual(["<a>hello</a>", `${big}end`]);
    for (const [i, e] of entries.entries()) {
      expect(e.method).toBe(8);
      expect(e.flags & 0x8).toBe(0); // no data descriptor
      expect(e.size).toBe(enc(texts[i]!).length);
      expect(e.crc).toBe(crc32(enc(texts[i]!)));
    }
    // compressed: the repeated text shrinks a lot
    expect(bytes.length).toBeLessThan(big.length / 10);
  });

  it("stores the entries uncompressed when the browser cannot deflate", async () => {
    vi.stubGlobal("CompressionStream", undefined);
    expect(canDeflate()).toBe(false);
    const { bytes, big } = await twoParts();
    const entries = zipEntries(bytes);
    expect(entries.map((e) => e.method)).toEqual([0, 0]);
    expect(Buffer.from(entries[1]!.data).toString("utf-8")).toBe(`${big}end`);
    expect(entries[1]!.crc).toBe(crc32(enc(`${big}end`)));
  });

  it("refuses an entry name outside the plain set", async () => {
    await expect(new ZipWriter().add("../x", [enc("x")])).rejects.toThrow();
  });

  it("refuses the same entry name twice", async () => {
    const zip = new ZipWriter();
    await zip.add("a.xml", [enc("1")]);
    await expect(zip.add("a.xml", [enc("2")])).rejects.toThrow(/duplicate/);
  });
});
