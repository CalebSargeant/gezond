export interface Ingredient {
  item: string;
  amount: string;
}

export interface Recipe {
  id: string;
  name: string;
  servings: number;
  ingredients: Ingredient[];
  steps: string;
  source: string;
  /** Repeats as a weekly dinner; with more than two of these, they take turns. */
  weekly: boolean;
  /** The Monday of the last week a meal plan used it, or "" when none has. */
  used: string;
}

export type Draft = Omit<Recipe, "id" | "used"> & { id?: string };

export interface Ceremony<T> {
  challenge_id: string;
  options: T;
}

export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

export async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const response = await fetch(path, {
    method,
    // Makes Access answer 401 instead of redirecting a fetch to its login page.
    headers: { "X-Requested-With": "XMLHttpRequest", ...(body === undefined ? {} : { "Content-Type": "application/json" }) },
    body: body === undefined ? null : JSON.stringify(body),
    signal: AbortSignal.timeout(20_000),
  });
  if (!response.ok) {
    const detail = (await response.json().catch(() => ({}))) as { error?: string };
    throw new ApiError(response.status, detail.error ?? `HTTP ${String(response.status)}`);
  }
  return (response.status === 204 ? undefined : await response.json()) as T;
}

export function blank(): Draft {
  return { name: "", servings: 4, ingredients: [{ item: "", amount: "" }], steps: "", source: "", weekly: false };
}

/** Rows as the API takes them: trimmed, and none without an item. */
export function rows(items: Ingredient[]): Ingredient[] {
  return items.map(({ item, amount }) => ({ item: item.trim(), amount: amount.trim() })).filter(({ item }) => item);
}

/** What the API takes: trimmed fields and no empty ingredient rows. */
export function payload(draft: Draft): Omit<Draft, "id"> {
  return {
    name: draft.name.trim(),
    servings: draft.servings,
    ingredients: rows(draft.ingredients),
    steps: draft.steps.trim(),
    source: draft.source.trim(),
    weekly: draft.weekly,
  };
}
