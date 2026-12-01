// In-browser patching: applies an xdelta (VCDIFF, RFC 3284) patch to the player's own dump.
// Nothing leaves the player's computer.
const VCDiff = (() => {
  const hex = buf => Array.from(new Uint8Array(buf), b => b.toString(16).padStart(2, '0')).join('');
  const sha1 = async bytes => hex(await crypto.subtle.digest('SHA-1', bytes));
  const tick = () => new Promise(r => setTimeout(r, 0));

  // ---- VCDIFF ----
  const NOOP = 0, ADD = 1, RUN = 2, COPY = 3;
  const TABLE = (() => { // RFC 3284's default code table: [type1, size1, mode1, type2, size2, mode2] per code
    const t = [[RUN, 0, 0, NOOP, 0, 0], [ADD, 0, 0, NOOP, 0, 0]];
    for (let s = 1; s <= 17; s++) t.push([ADD, s, 0, NOOP, 0, 0]);
    for (let m = 0; m <= 8; m++) {
      t.push([COPY, 0, m, NOOP, 0, 0]);
      for (let s = 4; s <= 18; s++) t.push([COPY, s, m, NOOP, 0, 0]);
    }
    for (let m = 0; m <= 8; m++) {
      for (let a = 1; a <= 4; a++) {
        for (let s = 4; s <= (m < 6 ? 6 : 4); s++) t.push([ADD, a, 0, COPY, s, m]);
      }
    }
    for (let m = 0; m <= 8; m++) t.push([COPY, 4, m, ADD, 1, 0]);
    return t;
  })();

  function adler32(b, from, to) {
    let a = 1, s = 0;
    for (let i = from; i < to;) {
      const stop = Math.min(to, i + 3800); // keeps s below 2^53 between reductions
      for (; i < stop; i++) { a += b[i]; s += a; }
      a %= 65521; s %= 65521;
    }
    return ((s << 16) | a) >>> 0;
  }

  // Apply PATCH (a VCDIFF file) to SOURCE; onProgress(fraction) now and then. Returns the target. noChecksums is for
  // the test, which decodes the real patch against a stand-in source.
  async function vcdiff(source, patch, onProgress, noChecksums) {
    let p = 0;
    const byte = () => {
      if (p >= patch.length) throw new Error('the patch ends too soon');
      return patch[p++];
    };
    const varint = () => {
      let n = 0, b;
      do { b = byte(); n = n * 128 + (b & 0x7f); } while (b & 0x80);
      return n;
    };
    if (byte() !== 0xd6 || byte() !== 0xc3 || byte() !== 0xc4 || byte() !== 0) throw new Error('not an xdelta patch');
    const hdr = byte();
    if (hdr & 1) throw new Error('the patch uses secondary compression, which this page can\'t read');
    if (hdr & 2) throw new Error('the patch uses its own code table, which this page can\'t read');
    if (hdr & 4) { const n = varint(); p += n; } // xdelta3's application header (the file names)
    const first = p;

    // the target's size: the windows' sizes, read ahead
    let total = 0;
    while (p < patch.length) {
      const win = byte();
      if (win & 3) { varint(); varint(); }
      const deltaLen = varint(), end = p + deltaLen;
      total += varint();
      p = end;
    }
    const out = new Uint8Array(total);
    let outAt = 0;
    p = first;

    const near = new Array(4), same = new Array(768);
    let windows = 0;
    while (p < patch.length) {
      const win = byte();
      let segLen = 0, segPos = 0, seg = null;
      if (win & 3) {
        segLen = varint();
        segPos = varint();
        seg = win & 1 ? source : out; // VCD_SOURCE, or VCD_TARGET: an earlier part of the target
        if (segPos + segLen > (win & 1 ? source.length : outAt)) throw new Error('the patch reads past the game\'s end');
      }
      varint(); // the delta encoding's length
      const winLen = varint();
      if (byte() !== 0) throw new Error('the patch uses secondary compression, which this page can\'t read');
      const dataLen = varint(), instLen = varint(), addrLen = varint();
      let checksum = null;
      if (win & 4) { // xdelta3's VCD_ADLER32: the window's target checksum
        checksum = ((byte() << 24) | (byte() << 16) | (byte() << 8) | byte()) >>> 0;
      }
      let d = p, i = d + dataLen, a = i + instLen;
      const instEnd = a, addrEnd = a + addrLen;
      if (addrEnd > patch.length) throw new Error('the patch ends too soon');
      p = addrEnd;

      const winStart = outAt;
      near.fill(0); same.fill(0);
      let nextNear = 0;
      const vi = () => { // a varint from the instructions
        let n = 0, b;
        do { b = patch[i++]; n = n * 128 + (b & 0x7f); } while (b & 0x80);
        return n;
      };
      const va = () => {
        let n = 0, b;
        do { b = patch[a++]; n = n * 128 + (b & 0x7f); } while (b & 0x80);
        return n;
      };
      const run = (type, size, mode) => {
        if (type === NOOP) return;
        if (size === 0) size = vi();
        if (outAt + size > winStart + winLen) throw new Error('the patch is damaged');
        if (type === ADD) {
          out.set(patch.subarray(d, d + size), outAt);
          d += size; outAt += size;
        } else if (type === RUN) {
          out.fill(patch[d++], outAt, outAt + size);
          outAt += size;
        } else {
          const here = segLen + (outAt - winStart);
          let addr;
          if (mode === 0) addr = va();
          else if (mode === 1) addr = here - va();
          else if (mode < 6) addr = near[mode - 2] + va();
          else addr = same[(mode - 6) * 256 + patch[a++]];
          near[nextNear] = addr; nextNear = (nextNear + 1) & 3;
          same[addr % 768] = addr;
          if (addr >= here) throw new Error('the patch is damaged');
          let left = size;
          if (addr < segLen) { // from the source segment
            const n = Math.min(left, segLen - addr);
            const from = segPos + addr;
            if (seg === out) for (let k = 0; k < n; k++) out[outAt + k] = out[from + k];
            else out.set(seg.subarray(from, from + n), outAt);
            outAt += n; left -= n; addr = segLen;
          }
          // from this window's own target, which may overlap what's being written: byte by byte
          let from = winStart + (addr - segLen);
          for (let k = 0; k < left; k++) out[outAt + k] = out[from + k];
          outAt += left;
        }
      };
      while (i < instEnd) {
        const c = TABLE[patch[i++]];
        run(c[0], c[1], c[2]);
        run(c[3], c[4], c[5]);
      }
      if (outAt !== winStart + winLen || d !== instEnd - instLen || a !== addrEnd) throw new Error('the patch is damaged');
      if (checksum !== null && !noChecksums && adler32(out, winStart, outAt) !== checksum) {
        throw new Error('the patched game came out wrong (a window\'s checksum): is this the right dump for this patch?');
      }
      if (++windows % 16 === 0) {
        if (onProgress) onProgress(outAt / total);
        await tick();
      }
    }
    if (onProgress) onProgress(1);
    return out;
  }

  return { sha1, vcdiff };
})();
