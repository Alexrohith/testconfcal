import type { ConferenceQuery } from "@/src/types/api";

export const MAX_COMPARISON_CONFERENCES = 3;

const EXPLORE_PARAMETER_NAMES = [
  "search",
  "country",
  "category",
  "deadline",
  "page",
  "compare",
] as const;

const EXPLORE_PARAMETER_SET = new Set<string>(EXPLORE_PARAMETER_NAMES);
const INTERNAL_ORIGIN = "https://confcal.invalid";

export interface ExploreUrlState {
  search: string;
  country: string;
  category: string;
  deadline: ConferenceQuery["deadline"];
  page: number;
  comparisonIds: number[];
  canonicalQueryString: string;
  listingQueryString: string;
}

function firstNonEmpty(values: string[]): string {
  return values.map((value) => value.trim()).find(Boolean) ?? "";
}

function parsePage(values: string[]): number | undefined {
  for (const value of values) {
    const normalized = value.trim();
    if (!/^\d+$/.test(normalized)) continue;
    const page = Number(normalized);
    if (Number.isSafeInteger(page) && page > 0) return page;
  }
  return undefined;
}

function parseDeadline(values: string[]): ConferenceQuery["deadline"] {
  return values.find((value): value is NonNullable<ConferenceQuery["deadline"]> => (
    value === "upcoming" || value === "7days" || value === "passed" || value === "none"
  ));
}

export function parseComparisonIds(value: string | null): number[] {
  if (!value) return [];
  const ids: number[] = [];
  const seen = new Set<number>();

  for (const item of value.split(",")) {
    const normalized = item.trim();
    if (!/^\d+$/.test(normalized)) continue;
    const id = Number(normalized);
    if (!Number.isSafeInteger(id) || id < 1 || seen.has(id)) continue;
    seen.add(id);
    ids.push(id);
    if (ids.length === MAX_COMPARISON_CONFERENCES) break;
  }
  return ids;
}

export function writeComparisonIds(params: URLSearchParams, ids: number[]): void {
  const validIds = parseComparisonIds(ids.join(","));
  if (validIds.length > 0) params.set("compare", validIds.join(","));
  else params.delete("compare");
}

export function readExploreUrlState(query: string): ExploreUrlState {
  const source = new URLSearchParams(query);
  const search = firstNonEmpty(source.getAll("search"));
  const country = firstNonEmpty(source.getAll("country"));
  const category = firstNonEmpty(source.getAll("category"));
  const deadline = parseDeadline(source.getAll("deadline"));
  const page = parsePage(source.getAll("page")) ?? 1;
  const comparisonIds = source.getAll("compare")
    .map(parseComparisonIds)
    .find((ids) => ids.length > 0) ?? [];

  const canonicalParams = new URLSearchParams();
  for (const [key, value] of source) {
    if (!EXPLORE_PARAMETER_SET.has(key)) canonicalParams.append(key, value);
  }
  if (search) canonicalParams.set("search", search);
  if (country) canonicalParams.set("country", country);
  if (category) canonicalParams.set("category", category);
  if (deadline) canonicalParams.set("deadline", deadline);
  if (page > 1) canonicalParams.set("page", String(page));
  writeComparisonIds(canonicalParams, comparisonIds);

  const listingParams = new URLSearchParams();
  if (search) listingParams.set("search", search);
  if (country) listingParams.set("country", country);
  if (category) listingParams.set("category", category);
  if (deadline) listingParams.set("deadline", deadline);
  if (page > 1) listingParams.set("page", String(page));

  return {
    search,
    country,
    category,
    deadline,
    page,
    comparisonIds,
    canonicalQueryString: canonicalParams.toString(),
    listingQueryString: listingParams.toString(),
  };
}

export function getSafeExploreReturnPath(value: string | null | undefined): string {
  if (!value || !value.startsWith("/") || value.startsWith("//") || value.includes("\\")) {
    return "/explore";
  }

  try {
    const destination = new URL(value, INTERNAL_ORIGIN);
    if (destination.origin !== INTERNAL_ORIGIN || destination.pathname !== "/explore") {
      return "/explore";
    }
    return `${destination.pathname}${destination.search}${destination.hash}`;
  } catch {
    return "/explore";
  }
}

export function buildConferenceDetailHref(conferenceId: number, returnTo: string): string {
  const safeReturnPath = getSafeExploreReturnPath(returnTo);
  const query = new URLSearchParams({ returnTo: safeReturnPath });
  return `/conference/${encodeURIComponent(String(conferenceId))}?${query.toString()}`;
}
