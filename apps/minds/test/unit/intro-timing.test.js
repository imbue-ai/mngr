// Unit tests for the loading document's intro.
//
// Run with: pnpm --dir apps/minds test:unit   (or: node --test test/unit/)
//
// The intro is in two halves. The arrival is physics (electron/intro-pop.js)
// and has no schedule; the departure is derived from the timing numbers by the
// pure helper in electron/intro-timing.js, which shell.html drives its CSS
// delays from.

const { test } = require('node:test');
const assert = require('node:assert/strict');
const { INTRO_TIMING, computeDepartureSchedule } = require('../../electron/intro-timing');
const { createPopRig, ARRIVAL_PAD, TUNING } = require('../../electron/intro-pop');
const { LETTERS, BOX, MARK, JOINS } = require('../../electron/intro-letters');
const { parsePath } = require('../../electron/intro-wobble');
const { letterMap, joinPath } = require('../../electron/intro-glue');

test('the lockup sets off once the loader is gone, and parks a travel later', () => {
  const schedule = computeDepartureSchedule(INTRO_TIMING);
  assert.equal(schedule.travelAt, INTRO_TIMING.loaderFadeMs + INTRO_TIMING.travelGapMs);
  assert.equal(schedule.parkedAt, schedule.travelAt + INTRO_TIMING.travelMs);
});

test('the page settles once the mark has parked', () => {
  const schedule = computeDepartureSchedule(INTRO_TIMING);
  assert.equal(schedule.settledAt, schedule.parkedAt + INTRO_TIMING.settleMs);
});

test('a departure with no loader to clear sets off straight away', () => {
  // A launch that was ready before the wait became worth reporting has nothing
  // to fade out, so the mark must not sit through a fade with no subject.
  const schedule = computeDepartureSchedule({ ...INTRO_TIMING, loaderFadeMs: 0 });
  assert.equal(schedule.travelAt, INTRO_TIMING.travelGapMs);
  assert.equal(
    schedule.settledAt,
    computeDepartureSchedule(INTRO_TIMING).settledAt - INTRO_TIMING.loaderFadeMs,
  );
});

test('a loader that is shown is shown for longer than it takes to appear', () => {
  // The minimum has to outlast the fade, or the loader would still be arriving
  // when it is told to leave.
  assert.ok(
    INTRO_TIMING.loaderMinMs > INTRO_TIMING.loaderFadeMs,
    `${INTRO_TIMING.loaderMinMs}ms is not longer than the ${INTRO_TIMING.loaderFadeMs}ms fade`,
  );
});

test('the departure stays under three seconds', () => {
  // A hard ceiling on what the film adds AFTER the app is ready -- every
  // millisecond here is one the user waits with the app already up behind the
  // page.
  const schedule = computeDepartureSchedule(INTRO_TIMING);
  assert.ok(schedule.settledAt < 3000, `settled at ${schedule.settledAt}ms`);
});

test('the page is held empty for the lead before any letter lands', () => {
  // The window opens on the brand's colour and holds it for a beat. Stepped to
  // just before the lead is up, every letter must still be absent.
  const rig = createPopRig();
  for (let t = 0; t < TUNING.lead - 0.02; t += 1 / 120) rig.step(1 / 120);
  for (const letterFrame of rig.frame()) {
    assert.match(letterFrame.transform, /scale\(0 0\)/);
  }
  rig.step(0.05);
  assert.doesNotMatch(rig.frame()[0].transform, /scale\(0 0\)/, 'the first letter never arrived');
});

test('every letter arrives, and the word ends as the drawing itself', () => {
  // The rig has to come back to the Figma vector exactly: at rest it reports no
  // warp, which is what tells shell.html to restore the original path data.
  const rig = createPopRig();
  for (let t = 0; t < 10 && !rig.settled(); t += 1 / 60) rig.step(1 / 60);
  assert.ok(rig.settled(), 'the letters never settled');
  const frame = rig.frame();
  assert.equal(frame.length, LETTERS.length);
  for (const letterFrame of frame) {
    assert.equal(letterFrame.warp, null);
    assert.equal(letterFrame.transform, 'translate(0 0)');
  }
});

test('a letter that has not had its turn is absent, not full size', () => {
  // Its springs sit at zero with zero velocity, which is indistinguishable from
  // "finished" unless birth is checked first -- and a letter treated as
  // finished renders at full size before it has arrived.
  const rig = createPopRig();
  rig.step(TUNING.lead + 1 / 240);
  const frame = rig.frame();
  assert.match(frame[frame.length - 1].transform, /scale\(0 0\)/);
});

test('a join closes only once both its letters have arrived, and the word waits for every join', () => {
  const rig = createPopRig();
  assert.deepEqual(rig.glue(), JOINS.map(() => null));
  let sawOpenJoin = false;
  for (let t = 0; t < 10 && !rig.settled(); t += 1 / 60) {
    rig.step(1 / 60);
    const frame = rig.frame();
    rig.glue().forEach((progress, i) => {
      if (progress === null) return;
      if (progress < 0.5) sawOpenJoin = true;
      for (const index of JOINS[i].letters) {
        assert.doesNotMatch(frame[index].transform, /scale\(0 0\)/, `join ${i} closed onto a missing letter`);
      }
    });
  }
  assert.ok(rig.settled(), 'the word never settled');
  assert.ok(sawOpenJoin, 'no join was ever seen part-way closed');
  for (const progress of rig.glue()) {
    assert.ok(Math.abs(progress - 1) < 2e-3, `a join rests at ${progress}, not glued`);
  }
});

const samePoint = (p, q) => Math.hypot(p[0] - q[0], p[1] - q[1]) < 0.005;
const stay = (p) => p;

/** A join's patch as its points: where it starts, and its two curves. */
function patchCurves(join, progress) {
  const [patch] = parsePath(joinPath(join, progress, stay, stay));
  return { start: patch.start, first: patch.curves[0], second: patch.curves[1] };
}

test("glued, every join is one of the outline's own curves", () => {
  // The letters and their patches are swapped for the outline once the joins
  // have closed, so a patch that ended anywhere else would jump at the swap.
  // Each is the outline's curve from `a` to `b` cut in half.
  const half = (p, q) => [(p[0] + q[0]) / 2, (p[1] + q[1]) / 2];
  const bridges = [];
  for (const subpath of parsePath(MARK.d)) {
    let from = subpath.start;
    for (const curve of subpath.curves) {
      bridges.push([from, [curve[0], curve[1]], [curve[2], curve[3]], [curve[4], curve[5]]]);
      from = [curve[4], curve[5]];
    }
  }
  JOINS.forEach((join, i) => {
    const bridge = bridges.find(([from, , , to]) => samePoint(from, join.a) && samePoint(to, join.b));
    assert.ok(bridge, `the outline has no curve for join ${i}`);
    const [p0, p1, p2, p3] = bridge;
    const p01 = half(p0, p1);
    const p12 = half(p1, p2);
    const p23 = half(p2, p3);
    const p012 = half(p01, p12);
    const p123 = half(p12, p23);
    const { start, first, second } = patchCurves(join, 1);
    const drawn = [start, [first[0], first[1]], [first[2], first[3]], [first[4], first[5]]].concat([
      [second[0], second[1]],
      [second[2], second[3]],
      [second[4], second[5]],
    ]);
    const expected = [p0, p01, p012, half(p012, p123), p123, p23, p3];
    drawn.forEach((point, n) => {
      assert.ok(samePoint(point, expected[n]), `join ${i} leaves the outline at its point ${n}`);
    });
  });
});

test('unglued, a join lies on the crease and each end sits on its own letter', () => {
  const anchors = LETTERS.map((letter) =>
    parsePath(letter.d).flatMap((subpath) =>
      [subpath.start].concat(subpath.curves.map((curve) => [curve[4], curve[5]])),
    ),
  );
  JOINS.forEach((join, i) => {
    const { start, first, second } = patchCurves(join, 0);
    // The new point is on the crease and both its handles have no length.
    for (const point of [[first[2], first[3]], [first[4], first[5]], [second[0], second[1]]]) {
      assert.ok(samePoint(point, join.x), `join ${i} is off its crease`);
    }
    assert.ok(anchors[join.letters[0]].some((anchor) => samePoint(anchor, start)), `join ${i} starts off its letter`);
    assert.ok(
      anchors[join.letters[1]].some((anchor) => samePoint(anchor, [second[4], second[5]])),
      `join ${i} ends off its letter`,
    );
  });
});

test("a join's end goes where its letter's frame puts that point", () => {
  // The same two steps the letter's own path goes through: the warp, then the
  // scale about its centre.
  const moving = letterMap({ warp: (x, y) => [x + 1, y - 2], cx: 10, cy: 20, sx: 2, sy: 3 });
  assert.deepEqual(moving([14, 26]), [10 + (15 - 10) * 2, 20 + (24 - 20) * 3]);
  const resting = letterMap({ warp: null, cx: 10, cy: 20, sx: 1, sy: 1 });
  assert.deepEqual(resting([14, 26]), [14, 26]);
});

test('a straight edge in a letter is kept as the cubic that draws it', () => {
  // A line the parser dropped would close the letter across the gap, and one it
  // kept as a line would stay rigid while the rest of the outline bends.
  const [subpath] = parsePath('M0 0L30 60Z');
  assert.deepEqual(subpath.curves, [[10, 20, 20, 40, 30, 60]]);
});

/** The box a path's ink covers, walked along each curve rather than read off its control points. */
function inkBox(d) {
  const box = { minX: Infinity, minY: Infinity, maxX: -Infinity, maxY: -Infinity };
  for (const subpath of parsePath(d)) {
    let [fromX, fromY] = subpath.start;
    for (const curve of subpath.curves) {
      for (let step = 0; step <= 200; step++) {
        const t = step / 200;
        const u = 1 - t;
        const x = u * u * u * fromX + 3 * u * u * t * curve[0] + 3 * u * t * t * curve[2] + t * t * t * curve[4];
        const y = u * u * u * fromY + 3 * u * u * t * curve[1] + 3 * u * t * t * curve[3] + t * t * t * curve[5];
        box.minX = Math.min(box.minX, x);
        box.minY = Math.min(box.minY, y);
        box.maxX = Math.max(box.maxX, x);
        box.maxY = Math.max(box.maxY, y);
      }
      [fromX, fromY] = [curve[4], curve[5]];
    }
  }
  return box;
}

test("each letter's box is the box of its ink, and the outline fills the mark's", () => {
  // A letter pivots and wobbles about the centre of its box, and the lockup is
  // laid out from the mark's: a box copied from the wrong node would throw a
  // letter off its own middle, or land the outline somewhere the letters are not.
  const isClose = (a, b) => Math.abs(a - b) < 0.05;
  for (const letter of LETTERS) {
    const ink = inkBox(letter.d);
    assert.ok(isClose(ink.minX, letter.x0) && isClose(ink.minY, letter.y0), `the ${letter.ch} starts off its box`);
    assert.ok(
      isClose(ink.maxX, letter.x0 + letter.w) && isClose(ink.maxY, letter.y0 + letter.h),
      `the ${letter.ch} ends off its box`,
    );
  }
  const ink = inkBox(MARK.d);
  assert.ok(isClose(ink.minX, BOX.x) && isClose(ink.minY, BOX.y), 'the outline starts off the box');
  assert.ok(isClose(ink.maxX, BOX.x + BOX.w) && isClose(ink.maxY, BOX.y + BOX.h), 'the outline ends off the box');
});

test('the arrival never reaches outside the room the lockup leaves it', () => {
  // The lockup's viewBox is the drawing's box grown by ARRIVAL_PAD, and a letter
  // that reaches past that is clipped on screen. Re-measured here rather than
  // trusted: every control point of every letter, warped and transformed, across
  // the whole run -- so re-tuning the physics fails this instead of quietly
  // cutting a corner off the mark.
  const drawings = LETTERS.map((letter) => parsePath(letter.d));
  const rig = createPopRig();
  const seen = { minX: Infinity, minY: Infinity, maxX: -Infinity, maxY: -Infinity };

  for (let t = 0; t < 6 && !rig.settled(); t += 1 / 120) {
    rig.step(1 / 120);
    rig.frame().forEach((letterFrame, i) => {
      const parts = /translate\(([-\d.]+) ([-\d.]+)\) scale\(([-\d.]+) ([-\d.]+)\)/.exec(
        letterFrame.transform,
      );
      for (const subpath of drawings[i]) {
        const points = [subpath.start];
        for (const curve of subpath.curves) {
          points.push([curve[0], curve[1]], [curve[2], curve[3]], [curve[4], curve[5]]);
        }
        for (let [x, y] of points) {
          if (letterFrame.warp) [x, y] = letterFrame.warp(x, y);
          if (parts) {
            const [cx, cy, sx, sy] = parts.slice(1).map(Number);
            x = cx + (x - cx) * sx;
            y = cy + (y - cy) * sy;
          }
          // The letters are drawn in the artwork's own space, which is the
          // viewBox's, so there is nothing to map through.
          seen.minX = Math.min(seen.minX, x);
          seen.minY = Math.min(seen.minY, y);
          seen.maxX = Math.max(seen.maxX, x);
          seen.maxY = Math.max(seen.maxY, y);
        }
      }
    });
  }

  assert.ok(seen.minX >= BOX.x - ARRIVAL_PAD, `reached ${(BOX.x - seen.minX).toFixed(1)} past the left`);
  assert.ok(seen.minY >= BOX.y - ARRIVAL_PAD, `reached ${(BOX.y - seen.minY).toFixed(1)} past the top`);
  assert.ok(
    seen.maxX <= BOX.x + BOX.w + ARRIVAL_PAD,
    `reached ${(seen.maxX - BOX.x - BOX.w).toFixed(1)} past the right`,
  );
  assert.ok(
    seen.maxY <= BOX.y + BOX.h + ARRIVAL_PAD,
    `reached ${(seen.maxY - BOX.y - BOX.h).toFixed(1)} past the bottom`,
  );
});
