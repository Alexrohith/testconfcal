import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";
import ts from "typescript";

const source = await readFile(
  new URL("./email-preferences-state.ts", import.meta.url),
  "utf8",
);
const { outputText } = ts.transpileModule(source, {
  compilerOptions: {
    module: ts.ModuleKind.ESNext,
    target: ts.ScriptTarget.ES2022,
  },
});
const stateModule = await import(
  `data:text/javascript;base64,${Buffer.from(outputText).toString("base64")}`
);
const {
  emailPreferencesPageReducer,
  initialEmailPreferencesPageState,
} = stateModule;
const disabledPreferences = {
  daily_deadline_digest_enabled: false,
  weekly_new_conference_digest_enabled: false,
};

test("preferences page starts in loading state and handles load failures", () => {
  assert.equal(initialEmailPreferencesPageState.status, "loading");

  const failed = emailPreferencesPageReducer(initialEmailPreferencesPageState, {
    type: "load_failed",
    message: "Could not load preferences.",
  });
  assert.equal(failed.status, "load_error");
  assert.equal(failed.message, "Could not load preferences.");
});

test("save state reports progress and success with server-saved values", () => {
  const loaded = emailPreferencesPageReducer(initialEmailPreferencesPageState, {
    type: "loaded",
    preferences: disabledPreferences,
  });
  const saving = emailPreferencesPageReducer(loaded, { type: "save_started" });
  assert.equal(saving.status, "ready");
  assert.equal(saving.saving, true);

  const saved = emailPreferencesPageReducer(saving, {
    type: "save_succeeded",
    preferences: { ...disabledPreferences, daily_deadline_digest_enabled: true },
  });
  assert.equal(saved.status, "ready");
  assert.equal(saved.saving, false);
  assert.equal(saved.preferences.daily_deadline_digest_enabled, true);
  assert.equal(saved.feedback.kind, "success");
});

test("save failures preserve loaded preferences and expose an error state", () => {
  const loaded = emailPreferencesPageReducer(initialEmailPreferencesPageState, {
    type: "loaded",
    preferences: disabledPreferences,
  });
  const saving = emailPreferencesPageReducer(loaded, { type: "save_started" });
  const failed = emailPreferencesPageReducer(saving, {
    type: "save_failed",
    message: "Could not save preferences.",
  });

  assert.equal(failed.status, "ready");
  assert.equal(failed.saving, false);
  assert.deepEqual(failed.preferences, disabledPreferences);
  assert.equal(failed.feedback.kind, "error");
  assert.equal(failed.feedback.message, "Could not save preferences.");
});
