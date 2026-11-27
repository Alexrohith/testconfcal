import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile(new URL("./url-state.ts", import.meta.url), "utf8");
const { outputText } = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.ESNext,
    target: ts.ScriptTarget.ES2022,
  },
});
const urlStateModule = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);
const {
  buildConferenceDetailHref,
  getSafeExploreReturnPath,
  readExploreUrlState,
} = urlStateModule;

test("parses and normalizes duplicate and invalid Explore parameters", () => {
  const state = readExploreUrlState(
    "?search=%20machine%20learning%20&search=ignored&country=India&country=Japan" +
      "&category=machine_learning&deadline=invalid&deadline=upcoming" +
      "&page=0&page=003&compare=8,8,invalid,9,10,11&campaign=spring",
  );

  assert.equal(state.search, "machine learning");
  assert.equal(state.country, "India");
  assert.equal(state.category, "machine_learning");
  assert.equal(state.deadline, "upcoming");
  assert.equal(state.page, 3);
  assert.deepEqual(state.comparisonIds, [8, 9, 10]);
  assert.equal(
    state.canonicalQueryString,
    "campaign=spring&search=machine+learning&country=India&category=machine_learning" +
      "&deadline=upcoming&page=3&compare=8%2C9%2C10",
  );
  assert.equal(
    state.listingQueryString,
    "search=machine+learning&country=India&category=machine_learning&deadline=upcoming&page=3",
  );
});

test("uses defaults for empty or malformed values", () => {
  const state = readExploreUrlState(
    "?search=%20&country=&category=%20&deadline=unknown&page=-2&page=1.5&compare=0,nope",
  );

  assert.equal(state.search, "");
  assert.equal(state.country, "");
  assert.equal(state.category, "");
  assert.equal(state.deadline, undefined);
  assert.equal(state.page, 1);
  assert.deepEqual(state.comparisonIds, []);
  assert.equal(state.canonicalQueryString, "");
  assert.equal(state.listingQueryString, "");
});

test("restores shareable filter state from its canonical URL", () => {
  const initial = readExploreUrlState(
    "?search=vision&category=computer_vision&country=Japan&deadline=7days&page=2",
  );
  const restored = readExploreUrlState(initial.canonicalQueryString);

  assert.equal(restored.search, initial.search);
  assert.equal(restored.category, initial.category);
  assert.equal(restored.country, initial.country);
  assert.equal(restored.deadline, initial.deadline);
  assert.equal(restored.page, initial.page);
});

test("preserves a safe Explore destination in a conference link", () => {
  const returnTo = "/explore?search=robotics&country=Canada&page=2";
  const href = buildConferenceDetailHref(42, returnTo);
  const link = new URL(href, "https://confcal.invalid");

  assert.equal(link.pathname, "/conference/42");
  assert.equal(link.searchParams.get("returnTo"), returnTo);
  assert.equal(getSafeExploreReturnPath(link.searchParams.get("returnTo")), returnTo);
});

test("rejects unsafe or non-Explore return destinations", () => {
  assert.equal(getSafeExploreReturnPath("https://example.com/explore"), "/explore");
  assert.equal(getSafeExploreReturnPath("//example.com/explore"), "/explore");
  assert.equal(getSafeExploreReturnPath("/dashboard"), "/explore");
  assert.equal(getSafeExploreReturnPath("/explore-elsewhere"), "/explore");
});
