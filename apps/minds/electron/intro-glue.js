// The glue: what closes the crease between two letters once they have landed,
// so the six separate letters finish as the wordmark's one smooth outline.
//
// The trick is a point added to each join (see JOINS in intro-letters.js).
// Unglued, it sits on the crease with its handles at zero, and the curve
// through it lies along the two letters' own edges. Glued, it is where the
// outline has it, handles out, and the curve is the smooth bridge. Sliding the
// point and growing its handles between the two is the whole animation.
//
// It is drawn as a small filled patch over the letters rather than by redrawing
// them: bounded by that curve on the open side, and closed through a point
// inside the ink behind the crease. The mark is one flat colour, so a patch
// over the letters is indistinguishable from reshaping them, and where it
// overlaps them does not matter.
//
// Wrapped so nothing reaches the page's global scope but the namespace below:
// shell.html loads these as classic scripts, which share one top-level lexical
// scope, so a `const` here collides with one of the same name in a sibling.

(function () {
  /**
   * Where a letter's frame (intro-pop.js) puts a point of its resting drawing:
   * through the wobble, then the scale about its centre -- the same two steps
   * its own path goes through. The identity for a letter at rest.
   */
  function letterMap(frame) {
    return ([x, y]) => {
      const [wx, wy] = frame.warp ? frame.warp(x, y) : [x, y];
      return [frame.cx + (wx - frame.cx) * frame.sx, frame.cy + (wy - frame.cy) * frame.sy];
    };
  }

  /**
   * The patch for one join at `progress` (0 = on the crease, 1 = glued; the
   * spring may carry it a little past 1).
   *
   * The two letters may still be ringing very slightly when their join starts
   * to close, so nothing here assumes they are at rest: each end of the bridge
   * goes wherever its own letter currently has it, and the new point, which
   * belongs to neither, rides half-way between the two.
   */
  function joinPath(join, progress, first, second) {
    const between = (p) => {
      const [ax, ay] = first(p);
      const [bx, by] = second(p);
      return [(ax + bx) / 2, (ay + by) / 2];
    };
    const { m, x } = join;
    // The new point slides from the crease to its place, and its handles grow
    // from nothing to their drawn length as it goes.
    const at = [x[0] + (m[0] - x[0]) * progress, x[1] + (m[1] - x[1]) * progress];
    const handle = (h) => [at[0] + (h[0] - m[0]) * progress, at[1] + (h[1] - m[1]) * progress];
    const f = ([px, py]) => `${px.toFixed(3)} ${py.toFixed(3)}`;
    return (
      `M${f(first(join.a))}` +
      `C${f(first(join.aOut))} ${f(between(handle(join.mIn)))} ${f(between(at))}` +
      `C${f(between(handle(join.mOut)))} ${f(second(join.bIn))} ${f(second(join.b))}` +
      `L${f(between(join.p))}Z`
    );
  }

  const introGlue = { letterMap, joinPath };

  // Loaded by shell.html with a plain script tag (the renderer has no require),
  // and required by the node unit tests.
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = introGlue;
  }
  if (typeof window !== 'undefined') {
    window.mindsIntroGlue = introGlue;
  }
})();
