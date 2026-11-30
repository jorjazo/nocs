import assert from "node:assert/strict";
import { test } from "node:test";
import { offer } from "./secure.ts";

const file = new File(["x"], "NOCS.jpg", { type: "image/jpeg" });

test("a share ends shared, cancelled, or waiting for another tap", async () => {
  let given: ShareData | null = null;
  const shared = await offer(file, async (data) => {
    given = data;
  });
  assert.equal(shared, "shared");
  assert.deepEqual(given, { files: [file] });
  const fails = (name: string) => offer(file, () => Promise.reject(new DOMException("no", name)));
  assert.equal(await fails("AbortError"), "cancelled");
  assert.equal(await fails("InvalidStateError"), "cancelled");
  assert.equal(await fails("NotAllowedError"), "needsTap");
  let thrown = "";
  await fails("DataError").catch((e: unknown) => (thrown = e instanceof Error ? e.name : "?"));
  assert.equal(thrown, "DataError");
});
