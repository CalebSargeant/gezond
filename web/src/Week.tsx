import { useEffect, useState } from "react";

import { ApiError, call } from "./api";

export interface Portion {
  name: string;
  text: string;
  kcal: number;
  protein: number;
}

export interface Meal {
  meal: string;
  people: Portion[];
}

export interface Day {
  day: string;
  date: string;
  cook: boolean;
  dinner: string;
  meals: Meal[];
  totals: { name: string; kcal: number; protein: number }[];
}

export interface PlanRecipe {
  day: string;
  title: string;
  url: string;
  by: string;
  changes: string;
  schedule: string;
  ingredients: string[];
  split: { name: string; kcal: number; protein: number }[];
}

/** One week as the planner saves it. */
export interface Week {
  monday: string;
  cook: string[];
  people: { name: string; kcal: number; protein: number | null }[];
  notes: string[];
  offers: string;
  from_house?: string[];
  /** shortcut: weeks planned before the house list say freezer; drop it once those weeks are past (Jan 2027). */
  freezer?: string[];
  days: Day[];
  recipes: PlanRecipe[];
  shopping: { aisle: string; items: { qty: number; label: string; price: number; for: string }[] }[];
  pantry: string[];
  total: number;
  food: number;
}

/** A date as YYYY-MM-DD in the phone's own time zone. */
export function localISO(date: Date): string {
  return [date.getFullYear(), date.getMonth() + 1, date.getDate()].map((n) => String(n).padStart(2, "0")).join("-");
}

/** The day to open on: today when it's in the week, else the week's Monday. */
export function startDay(week: Week, today: string): string {
  return week.days.some((d) => d.date === today) ? today : (week.days[0]?.date ?? week.monday);
}

/** Whether everyone at a meal eats the same thing, so it shows once. */
export function shared(meal: Meal): boolean {
  return meal.people.length > 1 && meal.people.every((p) => p.text === meal.people[0]?.text);
}

const PERSON = "plan.person";

function remembered(): string {
  try {
    return localStorage.getItem(PERSON) ?? "";
  } catch {
    return "";
  }
}

function remember(name: string) {
  try {
    localStorage.setItem(PERSON, name);
  } catch {
    // Private browsing: the choice lasts until the page closes.
  }
}

const LONG: Intl.DateTimeFormatOptions = { weekday: "long", day: "numeric", month: "long" };

function dateText(iso: string, options: Intl.DateTimeFormatOptions): string {
  return new Date(`${iso}T12:00:00`).toLocaleDateString([], options);
}

function RecipeTitle({ r }: { r: PlanRecipe }) {
  return r.url ? (
    <a href={r.url} target="_blank" rel="noopener noreferrer">
      {r.title}
    </a>
  ) : (
    <>{r.title}</>
  );
}

function kcal(n: number): string {
  return `${n.toLocaleString()} kcal`;
}

export function WeekView({ onFail }: { onFail: (e: unknown) => void }) {
  const [weeks, setWeeks] = useState<Week[] | null>(null);
  const [index, setIndex] = useState(0);
  const [day, setDay] = useState("");
  const [person, setPerson] = useState(remembered);

  useEffect(() => {
    call<{ weeks: Week[] }>("GET", "/api/plan").then(
      ({ weeks: got }) => setWeeks(got),
      // Until the server and tunnel know the route, the tab says there's no plan rather than failing.
      (e: unknown) => (e instanceof ApiError && e.status === 404 ? setWeeks([]) : onFail(e)),
    );
  }, []);

  if (weeks === null) return <p className="muted">Loading...</p>;
  const today = localISO(new Date());
  const week = weeks[Math.min(index, weeks.length - 1)];
  const shown = week?.days.find((d) => d.date === (day || startDay(week, today))) ?? week?.days[0];
  if (!week || !shown) {
    return <p className="muted">No meal plan yet. Next week's comes on Friday evening, with the shopping list in Slack.</p>;
  }
  const who = week.people.some((p) => p.name === person) ? person : "";
  const target = week.people.find((p) => p.name === who);
  const proteinFor = (name: string) => week.people.find((p) => p.name === name)?.protein;
  const dayOf = (code: string) => week.days.find((d) => d.day === code)?.date ?? week.monday;
  const fromHouse = week.from_house ?? week.freezer ?? [];
  const label = (w: Week) =>
    w.days.some((d) => d.date === today)
      ? "This week"
      : w.monday > today
        ? "Next week"
        : `Week of ${dateText(w.monday, { day: "numeric", month: "long" })}`;

  function choose(name: string) {
    setPerson(name);
    remember(name);
  }

  return (
    <section className="week">
      {weeks.length === 1 ? (
        <h1>{label(week)}</h1>
      ) : (
        <div className="chips" role="group" aria-label="Week">
          {weeks.map((w, n) => (
            <button
              key={w.monday}
              type="button"
              aria-pressed={w === week}
              onClick={() => {
                setIndex(n);
                setDay("");
              }}
            >
              {label(w)}
            </button>
          ))}
        </div>
      )}
      <p className="muted">
        {dateText(week.monday, LONG)} to {dateText(week.days.at(-1)?.date ?? week.monday, LONG)}. Every dinner covers the
        next night too.
      </p>
      <div className="chips" role="group" aria-label="Whose food">
        {["", ...week.people.map((p) => p.name)].map((name) => (
          <button key={name || "everyone"} type="button" aria-pressed={who === name} onClick={() => choose(name)}>
            {name || "Everyone"}
          </button>
        ))}
      </div>
      {target && (
        <p className="muted">
          {target.name}'s target is {kcal(target.kcal)}
          {target.protein ? ` and ${target.protein} g protein` : ""} a day.
        </p>
      )}
      <div className="days" role="group" aria-label="Day">
        {week.days.map((d) => (
          <button
            key={d.date}
            type="button"
            className={d.date === today ? "today" : undefined}
            aria-pressed={d.date === shown.date}
            aria-label={`${dateText(d.date, LONG)}${d.date === today ? ", today" : ""}`}
            onClick={() => setDay(d.date)}
          >
            <span>{d.day}</span>
            <span className="muted">{Number(d.date.slice(8))}</span>
          </button>
        ))}
      </div>

      <h2>{dateText(shown.date, LONG)}</h2>
      {shown.cook && <p className="cook">Cook tonight: {shown.dinner}, with enough for tomorrow.</p>}
      {week.recipes
        .filter((r) => r.day === shown.day)
        .map((r) => (
          <p key={r.title}>
            <RecipeTitle r={r} />{" "}
            <span className="muted">{r.schedule}</span>
          </p>
        ))}
      <ul className="meals">
        {shown.meals.map((m) => {
          const rows = m.people.filter((p) => !who || p.name === who);
          if (rows.length === 0) return null;
          return (
            <li key={m.meal}>
              <h3>{m.meal}</h3>
              {!who && shared(m) ? (
                <>
                  <p>{m.people[0]?.text}</p>
                  <p className="muted">{m.people.map((p) => `${p.name} ${kcal(p.kcal)}`).join(" · ")}</p>
                </>
              ) : (
                rows.map((p) => (
                  <p key={p.name}>
                    {!who && <span className="name">{p.name}: </span>}
                    {p.text} <span className="muted">{kcal(p.kcal)}</span>
                  </p>
                ))
              )}
            </li>
          );
        })}
      </ul>
      <p className="muted">
        Day total:{" "}
        {shown.totals
          .filter((t) => !who || t.name === who)
          .map((t) => `${t.name} ${kcal(t.kcal)}${proteinFor(t.name) ? `, ${t.protein} g protein` : ""}`)
          .join(" · ")}
      </p>

      <h2>Recipes this week</h2>
      {week.recipes.map((r) => (
        <article className="card" key={`${r.day} ${r.title}`}>
          <p className="muted">{dateText(dayOf(r.day), { weekday: "long" })}</p>
          <h3>
            <RecipeTitle r={r} />{" "}
            <span className="muted">{r.by}</span>
          </h3>
          <p>{r.changes}</p>
          <p className="muted">{r.schedule}</p>
          <details>
            <summary>Ingredients for the whole batch</summary>
            <ul>
              {r.ingredients.map((i) => (
                <li key={i}>{i}</li>
              ))}
            </ul>
          </details>
          <p className="muted">
            Each meal:{" "}
            {r.split
              .filter((s) => !who || s.name === who)
              .map((s) => `${s.name} ${kcal(s.kcal)}`)
              .join(" · ")}
          </p>
        </article>
      ))}

      {(week.notes.length > 0 || fromHouse.length > 0 || week.offers) && (
        <>
          <h2>Notes</h2>
          <ul className="notes">
            {fromHouse.length > 0 && <li>From the house, so not on the list: {fromHouse.join(", ")}.</li>}
            {week.notes.map((n) => (
              <li key={n}>{n}</li>
            ))}
            {week.offers && <li>{week.offers}</li>}
          </ul>
        </>
      )}

      <details className="card">
        <summary>
          Shopping list: {week.shopping.reduce((n, a) => n + a.items.length, 0)} products, €{week.total.toFixed(2)}
        </summary>
        <p className="muted">
          Untick what you have in the Slack post and press Add to AH basket. About €{week.food} of it is this week's food.
        </p>
        {week.shopping.map((a) => (
          <div key={a.aisle}>
            <h3>{a.aisle}</h3>
            <ul className="shop">
              {a.items.map((i) => (
                <li key={`${i.label} ${i.for}`}>
                  <span>
                    {i.qty}× {i.label} <span className="muted">{i.for}</span>
                  </span>
                  <span>€{i.price.toFixed(2)}</span>
                </li>
              ))}
            </ul>
          </div>
        ))}
        {week.pantry.length > 0 && <p className="muted">Check you have: {week.pantry.join(", ")}.</p>}
      </details>
    </section>
  );
}
