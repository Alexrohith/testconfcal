import type { EmailPreferences } from "@/src/types/api";

export type EmailPreferencesPageState =
  | { status: "loading" }
  | {
      status: "load_error";
      message: string;
      authenticationError: boolean;
    }
  | {
      status: "ready";
      preferences: EmailPreferences;
      saving: boolean;
      feedback:
        | { kind: "success"; message: string }
        | { kind: "error"; message: string; authenticationError: boolean }
        | null;
    };

export type EmailPreferencesPageAction =
  | { type: "loading" }
  | { type: "loaded"; preferences: EmailPreferences }
  | {
      type: "load_failed";
      message: string;
      authenticationError?: boolean;
    }
  | { type: "save_started" }
  | { type: "save_succeeded"; preferences: EmailPreferences }
  | {
      type: "save_failed";
      message: string;
      authenticationError?: boolean;
    };

export const initialEmailPreferencesPageState: EmailPreferencesPageState = {
  status: "loading",
};

export function emailPreferencesPageReducer(
  state: EmailPreferencesPageState,
  action: EmailPreferencesPageAction,
): EmailPreferencesPageState {
  switch (action.type) {
    case "loading":
      return initialEmailPreferencesPageState;
    case "loaded":
      return {
        status: "ready",
        preferences: action.preferences,
        saving: false,
        feedback: null,
      };
    case "load_failed":
      return {
        status: "load_error",
        message: action.message,
        authenticationError: action.authenticationError ?? false,
      };
    case "save_started":
      if (state.status !== "ready") return state;
      return { ...state, saving: true, feedback: null };
    case "save_succeeded":
      if (state.status !== "ready") return state;
      return {
        status: "ready",
        preferences: action.preferences,
        saving: false,
        feedback: { kind: "success", message: "Email preferences saved." },
      };
    case "save_failed":
      if (state.status !== "ready") return state;
      return {
        ...state,
        saving: false,
        feedback: {
          kind: "error",
          message: action.message,
          authenticationError: action.authenticationError ?? false,
        },
      };
  }
}
