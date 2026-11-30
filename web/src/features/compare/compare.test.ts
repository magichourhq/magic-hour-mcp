import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { compareWith, followCompared, startComparing } from "./compare.ts";

describe("startComparing", () => {
  it("pairs the selected output with the next one", () => {
    assert.deepEqual(startComparing(0, 3), [0, 1]);
  });

  it("wraps to the first output when the last one is selected", () => {
    assert.deepEqual(startComparing(2, 3), [2, 0]);
  });
});

describe("compareWith", () => {
  it("replaces the image that is not selected", () => {
    assert.deepEqual(compareWith([0, 1], 0, 2), [0, 2]);
  });

  it("keeps the selected image on its side", () => {
    assert.deepEqual(compareWith([0, 1], 1, 2), [2, 1]);
  });
});

describe("followCompared", () => {
  const paths = ["/a.png", "/b.png", "/c.png"];

  it("stays closed when nothing is compared", () => {
    assert.equal(followCompared(null, paths, paths), null);
  });

  it("keeps the pair when only the signatures change", () => {
    assert.deepEqual(followCompared([2, 0], paths, paths), [2, 0]);
  });

  it("follows both outputs when the order changes", () => {
    assert.deepEqual(followCompared([0, 2], paths, ["/c.png", "/a.png", "/b.png"]), [1, 0]);
  });

  it("closes when a compared output is gone", () => {
    assert.equal(followCompared([0, 2], paths, ["/a.png", "/b.png"]), null);
  });

  it("closes when a compared path is no longer unique", () => {
    assert.equal(followCompared([0, 1], paths, ["/a.png", "/b.png", "/b.png"]), null);
    assert.equal(followCompared([0, 1], ["/a.png", "/a.png", "/c.png"], paths), null);
  });

  it("closes when a refreshed output has no usable URL", () => {
    assert.equal(followCompared([0, 1], paths, ["/a.png", null, "/c.png"]), null);
  });
});
