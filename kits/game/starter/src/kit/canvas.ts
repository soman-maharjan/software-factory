/** Keeps a canvas filling its parent and sharp on every screen. Draw in CSS pixels. */
export function fitCanvas(canvas: HTMLCanvasElement, onSize: (width: number, height: number) => void) {
  const context = canvas.getContext('2d')!;
  const fit = () => {
    const { width, height } = canvas.parentElement!.getBoundingClientRect();
    const ratio = Math.min(3, window.devicePixelRatio || 1);
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    canvas.style.width = `${width}px`;
    canvas.style.height = `${height}px`;
    context.setTransform(ratio, 0, 0, ratio, 0, 0);
    onSize(width, height);
  };
  new ResizeObserver(fit).observe(canvas.parentElement!);
  fit();
  return context;
}
