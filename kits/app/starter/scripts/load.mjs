// Many people at once: 50 visitors for 10 seconds on the pages a signed-out person can reach.
const base = process.argv[2];
const paths = ['/login', '/api/health'];
const times = [];
let bad = 0;
const end = Date.now() + 10_000;
const visitor = async (n) => {
  for (let i = n; Date.now() < end; i++) {
    const began = performance.now();
    try {
      const answer = await fetch(base + paths[i % paths.length], { signal: AbortSignal.timeout(10_000) });
      await answer.arrayBuffer();
      if (!answer.ok) bad++;
    } catch {
      bad++;
    }
    times.push(performance.now() - began);
  }
};
await Promise.all(Array.from({ length: 50 }, (_, n) => visitor(n)));
times.sort((a, b) => a - b);
const p95 = Math.round(times[Math.floor(times.length * 0.95)] ?? 0);
console.log(`load: ${times.length} requests, ${bad} failed, 95% within ${p95} ms`);
if (bad > times.length * 0.001 || p95 > 2000 || times.length < 50) {
  console.error('LOAD FAIL: needs under 0.1% failed and 95% within 2000 ms');
  process.exit(1);
}
