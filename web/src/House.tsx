import { useEffect, useState, type FormEvent } from "react";

import { call, rows, type Ingredient } from "./api";

const EMPTY: Ingredient = { item: "", amount: "" };

/** The house list: food the family has beyond the planned weeks, which the next plan uses first. */
export function HouseView({ onFail }: { onFail: (e: unknown) => void }) {
  const [items, setItems] = useState<Ingredient[] | null>(null);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);

  useEffect(() => {
    call<{ house?: Ingredient[] }>("GET", "/api/plan").then(({ house }) => setItems([...(house ?? []), EMPTY]), onFail);
  }, []);

  if (items === null) return <p className="muted">Loading...</p>;

  function change(next: Ingredient[]) {
    setItems(next);
    setSaved(false);
  }

  function save(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    call<{ house: Ingredient[] }>("PUT", "/api/plan", { house: rows(items ?? []) })
      .then(({ house }) => {
        setItems([...house, EMPTY]);
        setSaved(true);
      }, onFail)
      .finally(() => setBusy(false));
  }

  return (
    <form className="house" onSubmit={save}>
      <h1>In the house</h1>
      <p className="muted">
        Food you have beyond what the planned weeks use: leftovers, opened packs, the freezer and the cupboards. The next
        meal plan cooks around it and doesn't buy what's here, then updates the list with what it leaves.
      </p>
      <p className="muted">
        Name each thing the way you would search for it at AH, in Dutch if you can. For leftovers, give the dish and how
        many portions.
      </p>
      {items.map((row, n) => (
        <div className="ingredient" key={n}>
          <input
            aria-label="Food"
            placeholder="walnoten"
            maxLength={100}
            value={row.item}
            onChange={(e) => change(items.map((r, i) => (i === n ? { ...r, item: e.target.value } : r)))}
          />
          <input
            aria-label="Amount"
            placeholder="300 g"
            maxLength={40}
            value={row.amount}
            onChange={(e) => change(items.map((r, i) => (i === n ? { ...r, amount: e.target.value } : r)))}
          />
          <button
            className="icon"
            type="button"
            aria-label={`Remove ${row.item || "row"}`}
            onClick={() => change(items.filter((_, i) => i !== n))}
          >
            ×
          </button>
        </div>
      ))}
      <button className="link" type="button" onClick={() => change([...items, EMPTY])}>
        Add a row
      </button>
      <div className="actions">
        <button className="primary" type="submit" disabled={busy}>
          Save
        </button>
        {saved && <span className="muted">Saved.</span>}
      </div>
    </form>
  );
}
