import { describe, expect, it } from "vitest";
import {
  ended,
  moved,
  REWRITE_LIMIT,
  writeRebuildingOnRefusal,
} from "./rebuiltWrite";

describe("writeRebuildingOnRefusal", () => {
  it("makes a write the connector accepts once, on the copy held", async () => {
    const writtenOn: [number, number][] = [];

    const result = await writeRebuildingOnRefusal<number, string>(
      7,
      (current, refusalCount) => {
        writtenOn.push([current, refusalCount]);
        return ended(`accepted on ${current}`);
      },
      () => "still moving",
    );

    expect(result).toBe("accepted on 7");
    expect(writtenOn).toEqual([[7, 0]]);
  });

  it("builds a refused write again on the copy each refusal answered", async () => {
    const writtenOn: [number, number][] = [];

    const result = await writeRebuildingOnRefusal<number, string>(
      7,
      async (current, refusalCount) => {
        writtenOn.push([current, refusalCount]);
        return refusalCount < 2
          ? moved(current + 10)
          : ended(`accepted on ${current}`);
      },
      () => "still moving",
    );

    expect(result).toBe("accepted on 27");
    expect(writtenOn).toEqual([
      [7, 0],
      [17, 1],
      [27, 2],
    ]);
  });

  it("gives up a copy that keeps moving after the limit of rebuilt writes", async () => {
    const writtenOn: number[] = [];

    const result = await writeRebuildingOnRefusal<number, string>(
      0,
      (current) => {
        writtenOn.push(current);
        return moved(current + 1);
      },
      () => "still moving",
    );

    expect(result).toBe("still moving");
    expect(writtenOn).toEqual(
      Array.from({ length: REWRITE_LIMIT + 1 }, (_, i) => i),
    );
  });
});
