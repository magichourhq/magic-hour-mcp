import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { compareWith, followCompared, startComparing } from "./compare.ts";

describe("compare", () => {
  const paths = ["/a.png", "/b.png", "/c.png"];

  it("starts with the selected output and the next one", () => {
    assert.deepEqual(startComparing(0, 3), [0, 1]);
    assert.deepEqual(startComparing(2, 3), [2, 0]);
  });

  it("replaces the image that is not selected", () => {
    assert.deepEqual(compareWith([0, 1], 0, 2), [0, 2]);
    assert.deepEqual(compareWith([0, 1], 1, 2), [2, 1]);
  });

  it("follows both outputs when the order changes", () => {
    assert.deepEqual(followCompared([0, 2], paths, ["/c.png", "/a.png", "/b.png"]), [1, 0]);
  });

  it("closes when a compared output is gone", () => {
    assert.equal(followCompared([0, 2], paths, ["/a.png", "/b.png"]), null);
  });
});
