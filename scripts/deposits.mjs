// Incoming-transfer (deposit) detection from raw System.Events — zero dependencies.
//
// System.Events holds SCALE-encoded Vec<EventRecord { phase, event, topics }>;
// every event is [pallet u8][variant u8][fields...]. Record sizes differ per
// event, so the vector is not walked. Instead the 32-byte account we watch is
// located inside the blob and the occurrence is classified by the index bytes
// that MUST precede it for the events we care about:
//
//   balances.Transfer    [Balances][02][from 32][to 32][amount 16]
//   assets.Transferred   [Assets ][02][assetId compact][from 32][to 32][amount 16]
//   assets.Issued        [Assets ][01][assetId compact][owner 32][amount 16]
//
// Pallet indices (chain metadata spec 2006000, verified against decoded events):
// Balances = 10 on Polkadot Asset Hub and Kusama People, Assets = 50 on Asset
// Hub. Variant indices come from the pallet Event enums (Balances: 2 = Transfer;
// Assets: 1 = Issued, 2 = Transferred). Reward-style credits (balances.Deposit
// #7, balances.Minted #10) are deliberately NOT reported: they fire with every
// collator reward payout and would be noise.
//
// After a runtime upgrade that reorders pallets, the scan keeps working but
// matches nothing — `nativePatterns` (raw count of [Balances][02] byte pairs in
// the scanned blocks) is written to status.json so "0 over hundreds of blocks on
// a busy chain" is visible.

export const DEFAULT_INDICES = { Balances: 10, Assets: 50 };
export const VARIANT = { Transfer: 2, Transferred: 2, Issued: 1 };

const u128 = (buf, o) => buf.readBigUInt64LE(o) | (buf.readBigUInt64LE(o + 8) << 64n);

// compact u32 stored in L bytes (1/2/4-byte modes), used for the asset id
function compactAt(buf, o, L) {
  if (L === 1) return buf[o] >> 2;
  if (L === 2) return (buf[o] | (buf[o + 1] << 8)) >>> 2;
  return ((buf[o] | (buf[o + 1] << 8) | (buf[o + 2] << 16) | (buf[o + 3] << 24)) >>> 0) & 0x3fffffff;
}

export function countIndexPairs(buf, pallet, variant) {
  let n = 0;
  for (let i = 0; i + 1 < buf.length; i++) if (buf[i] === pallet && buf[i + 1] === variant) n++;
  return n;
}

// targets: Buffer[] (32-byte AccountId). Returns Map(targetHex -> deposits[]).
export function parseDeposits(buf, targets, { indices = DEFAULT_INDICES, assetIds = null } = {}) {
  const out = new Map(targets.map((t) => ['0x' + t.toString('hex'), []]));
  const assets = assetIds?.length ? assetIds : null;
  for (const t of targets) {
    const list = out.get('0x' + t.toString('hex'));
    let q = buf.indexOf(t);
    while (q !== -1) {
      if (q + 48 <= buf.length) {
        // balances.Transfer: occurrence is the `to` field, `from` + indices precede it
        if (q >= 34 && buf[q - 34] === indices.Balances && buf[q - 33] === VARIANT.Transfer) {
          list.push({ kind: 'native', from: '0x' + buf.subarray(q - 32, q).toString('hex'), amount: u128(buf, q + 32) });
        } else if (assets) {
          // assets.Transferred: `to` field, preceded by `from`, compact asset id, indices
          for (const L of [1, 2, 4]) {
            const idAt = q - 32 - L;
            if (idAt < 2) continue;
            if (buf[idAt - 2] !== indices.Assets || buf[idAt - 1] !== VARIANT.Transferred) continue;
            const assetId = compactAt(buf, idAt, L);
            if (!assets.includes(assetId)) continue;
            list.push({ kind: 'asset', assetId, from: '0x' + buf.subarray(q - 32, q).toString('hex'), amount: u128(buf, q + 32) });
            break;
          }
          // assets.Issued: occurrence is the `owner` field, compact asset id + indices precede it
          for (const L of [1, 2, 4]) {
            const idAt = q - L;
            if (idAt < 2) continue;
            if (buf[idAt - 2] !== indices.Assets || buf[idAt - 1] !== VARIANT.Issued) continue;
            const assetId = compactAt(buf, idAt, L);
            if (!assets.includes(assetId)) continue;
            list.push({ kind: 'asset', assetId, from: null, amount: u128(buf, q + 32) });
            break;
          }
        }
      }
      q = buf.indexOf(t, q + 1);
    }
  }
  return out;
}

// Scans blocks [fromBlock..toBlock] (inclusive, expected <= finalized head) and
// stops at a contiguous block boundary when budgetMs is exhausted or an RPC
// call fails — `to` is then the last fully scanned block, so the next run can
// resume exactly there.
export async function scanDeposits({
  rpc, url, eventsKey, targets, indices = DEFAULT_INDICES, assetIds = [],
  fromBlock, toBlock, concurrency = 8, budgetMs = 150_000,
}) {
  const start = Date.now();
  const res = {
    from: fromBlock, to: fromBlock - 1, blocks: 0, truncated: false, error: null,
    nativePatterns: 0, assetPatterns: 0,
    deposits: new Map(targets.map((t) => ['0x' + t.toString('hex'), []])),
  };
  if (toBlock < fromBlock) return res;
  for (let base = fromBlock; base <= toBlock; base += concurrency) {
    const nums = [];
    for (let i = 0; i < concurrency && base + i <= toBlock; i++) nums.push(base + i);
    const rows = await Promise.all(nums.map(async (n) => {
      try {
        const hash = await rpc(url, 'chain_getBlockHash', [n]);
        if (!hash) return { n, err: 'block hash not available' };
        const raw = await rpc(url, 'state_getStorageAt', [eventsKey, hash]);
        return { n, buf: raw ? Buffer.from(raw.slice(2), 'hex') : null };
      } catch (e) {
        return { n, err: String(e.message || e).slice(0, 80) };
      }
    }));
    for (const r of rows) {
      if (r.err) { res.error = `block ${r.n}: ${r.err}`; return res; }
      res.to = r.n;
      res.blocks++;
      if (!r.buf) continue;
      res.nativePatterns += countIndexPairs(r.buf, indices.Balances, VARIANT.Transfer);
      res.assetPatterns += countIndexPairs(r.buf, indices.Assets, VARIANT.Transferred);
      const found = parseDeposits(r.buf, targets, { indices, assetIds });
      for (const [k, list] of found) if (list.length) res.deposits.get(k).push(...list.map((d) => ({ ...d, block: r.n })));
    }
    if (Date.now() - start > budgetMs) { res.truncated = true; break; }
  }
  return res;
}
