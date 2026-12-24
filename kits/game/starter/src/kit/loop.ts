/** Limits a frame, so a slow moment or a sleeping tab never makes things jump. */
export const frameSeconds = (previous: number, now: number, most = 0.05) => Math.min(most, Math.max(0, (now - previous) / 1000));

/** Calls `frame` once per screen refresh with the seconds since the last one. Stops while the tab is hidden. */
export function startLoop(frame: (seconds: number) => void, onHidden?: () => void): () => void {
  let id = 0;
  let last = performance.now();
  const tick = (now: number) => {
    const seconds = frameSeconds(last, now);
    last = now;
    frame(seconds);
    id = requestAnimationFrame(tick);
  };
  const start = () => {
    cancelAnimationFrame(id);
    last = performance.now();
    id = requestAnimationFrame(tick);
  };
  const visible = () => {
    if (document.hidden) {
      cancelAnimationFrame(id);
      onHidden?.();
    } else start();
  };
  document.addEventListener('visibilitychange', visible);
  start();
  return () => {
    cancelAnimationFrame(id);
    document.removeEventListener('visibilitychange', visible);
  };
}
