# Game kit

The project folder already has TypeScript, Vite, quick tests and lint set up and passing, and `src/kit` with a frame loop, a sharp
resizing canvas, seeded random numbers, saving, and sound made in code. Use and change them freely; do not set up again.

Build for the browser. Use plain canvas or Phaser for 2D and Three.js for 3D. Pick the
lightest one that does the job. It must run from static files.

- **Fun first.** Get the core action feeling good before adding content. Input answers within one frame. Add weight:
  easing, impact, particles, small screen movement, sound.
- **A whole game.** Title screen, how to play in a few words or by doing, a rising challenge, a win or an end, a score or
  progress worth beating, restart in one press, pause, and mute. Save progress on the device.
- **Fair.** Losing feels like the player's fault. Show danger before it hits. The first minute teaches; the third minute
  tests.
- **Art and sound are drawn in code** (shapes, shaders, generated textures, Web Audio), or come from free, openly licensed
  packages. One palette, one line weight, one light direction. No plain rectangles standing in for characters.
- **Controls:** keyboard and mouse, plus touch when it suits a phone.
- **Steady:** 60 frames a second on an ordinary laptop. Movement uses elapsed time, not frame count. Pause when hidden.
- Keep the rules apart from drawing, so rules can be tested quickly without a browser.
- For testing, expose `window.__game` with `state()` returning a small plain object (screen, score, lives, level, player
  position) and `seed(n)`. It must not be a way to win.
