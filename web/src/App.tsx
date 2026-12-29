import { useEffect, useState, type FormEvent } from "react";

import { ApiError, blank, call, payload, type Ceremony, type Draft, type Recipe } from "./api";
import { assertionJSON } from "./credential";
import { HouseView } from "./House";
import { WeekView } from "./Week";

function message(error: unknown): string {
  return error instanceof Error ? error.message : String(error);
}

/** Runs the passkey ceremony in the page, so it works inside the installed app. */
async function signIn(): Promise<string> {
  const { challenge_id, options } = await call<Ceremony<PublicKeyCredentialRequestOptionsJSON>>(
    "POST",
    "/api/auth/login/options",
  );
  const credential = await navigator.credentials.get({
    publicKey: PublicKeyCredential.parseRequestOptionsFromJSON(options),
  });
  if (!credential) throw new Error("no passkey chosen");
  const { email } = await call<{ email: string }>("POST", "/api/auth/login/verify", {
    challenge_id,
    credential: assertionJSON(credential),
  });
  return email;
}

export function App() {
  const [who, setWho] = useState<string | null | undefined>(undefined);
  const [error, setError] = useState("");

  useEffect(() => {
    call<{ email: string }>("GET", "/api/auth/me").then(
      ({ email }) => setWho(email),
      (e: unknown) => {
        setWho(null);
        if (!(e instanceof ApiError && e.status === 401)) setError(message(e));
      },
    );
  }, []);

  if (who === undefined) {
    return (
      <main className="page">
        <p className="muted">Loading...</p>
      </main>
    );
  }
  if (who === null) return <SignIn error={error} onSignedIn={setWho} />;
  return <Book onSignedOut={() => setWho(null)} />;
}

function SignIn({ error, onSignedIn }: { error: string; onSignedIn: (email: string) => void }) {
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState(error);

  function go() {
    setBusy(true);
    setProblem("");
    signIn().then(onSignedIn, (e: unknown) => {
      setBusy(false);
      const cancelled = e instanceof DOMException && e.name === "NotAllowedError";
      setProblem(cancelled ? "No passkey was used. Try again when you are ready." : message(e));
    });
  }

  return (
    <main className="page narrow">
      <h1>Gezond</h1>
      <p>The family's weekly meal plan, recipes and weigh-ins.</p>
      <button className="primary" type="button" disabled={busy} onClick={go}>
        Sign in with passkey
      </button>
      {problem && (
        <p className="error" role="alert">
          {problem}
        </p>
      )}
      <p className="muted">
        First time on this phone? Open this site in Safari and <a href="/enroll">add a passkey</a>.
      </p>
    </main>
  );
}

function Book({ onSignedOut }: { onSignedOut: () => void }) {
  const [recipes, setRecipes] = useState<Recipe[] | null>(null);
  const [editing, setEditing] = useState<Draft | null>(null);
  const [weighIns, setWeighIns] = useState(false);
  const [tab, setTab] = useState<"plan" | "recipes" | "house">("plan");
  const [error, setError] = useState("");

  function fail(e: unknown) {
    if (e instanceof ApiError && e.status === 401) onSignedOut();
    else setError(message(e));
  }

  function load() {
    call<Recipe[]>("GET", "/api/recipes").then(
      (got) => setRecipes([...got].sort((a, b) => a.name.localeCompare(b.name))),
      fail,
    );
  }

  useEffect(load, []);

  function signOut() {
    call("POST", "/api/auth/logout").then(onSignedOut, fail);
  }

  if (weighIns) return <WeighIns onBack={() => setWeighIns(false)} onFail={fail} />;
  if (editing) {
    return (
      <Editor
        draft={editing}
        onFail={fail}
        onDone={(changed) => {
          setEditing(null);
          if (changed) load();
        }}
      />
    );
  }
  return (
    <main className="page">
      <nav className="chips" aria-label="Sections">
        <button type="button" aria-pressed={tab === "plan"} onClick={() => setTab("plan")}>
          Meal plan
        </button>
        <button type="button" aria-pressed={tab === "recipes"} onClick={() => setTab("recipes")}>
          Recipes
        </button>
        <button type="button" aria-pressed={tab === "house"} onClick={() => setTab("house")}>
          In the house
        </button>
      </nav>
      {error && (
        <p className="error" role="alert">
          {error}
        </p>
      )}
      {tab === "plan" ? (
        <WeekView onFail={fail} />
      ) : tab === "house" ? (
        <HouseView onFail={fail} />
      ) : (
        <>
          <header className="bar">
            <h1>Recipes</h1>
            <button className="primary" type="button" onClick={() => setEditing(blank())}>
              Add
            </button>
          </header>
          {recipes === null ? (
            <p className="muted">Loading...</p>
          ) : recipes.length === 0 ? (
            <p className="muted">No recipes yet. Add the ones you like to cook, and the weekly meal plan uses them first.</p>
          ) : (
            <ul className="list">
              {recipes.map((recipe) => (
                <li key={recipe.id}>
                  <button className="row" type="button" onClick={() => setEditing(recipe)}>
                    <span className="name">{recipe.name}</span>
                    <span className="muted">
                      {recipe.weekly && "Weekly dinner, "}
                      {recipe.weekly ? "serves" : "Serves"} {recipe.servings},{" "}
                      {recipe.used ? `last planned the week of ${recipe.used}` : "not planned yet"}
                    </span>
                  </button>
                </li>
              ))}
            </ul>
          )}
        </>
      )}
      <div className="actions">
        <button className="link" type="button" onClick={() => setWeighIns(true)}>
          Weigh-ins from Apple Health
        </button>
        <button className="link" type="button" onClick={signOut}>
          Sign out
        </button>
      </div>
    </main>
  );
}

function Editor({
  draft,
  onDone,
  onFail,
}: {
  draft: Draft;
  onDone: (changed: boolean) => void;
  onFail: (error: unknown) => void;
}) {
  const [form, setForm] = useState<Draft>(draft);
  const [busy, setBusy] = useState(false);

  function set<K extends keyof Draft>(key: K, value: Draft[K]) {
    setForm((old) => ({ ...old, [key]: value }));
  }

  function setIngredient(n: number, field: "item" | "amount", value: string) {
    set(
      "ingredients",
      form.ingredients.map((ingredient, i) => (i === n ? { ...ingredient, [field]: value } : ingredient)),
    );
  }

  function run(work: Promise<unknown>) {
    setBusy(true);
    work.then(
      () => onDone(true),
      (e: unknown) => {
        setBusy(false);
        onFail(e);
      },
    );
  }

  function save(event: FormEvent) {
    event.preventDefault();
    run(form.id ? call("PUT", `/api/recipes/${form.id}`, payload(form)) : call("POST", "/api/recipes", payload(form)));
  }

  function remove() {
    if (form.id && confirm(`Delete ${form.name}?`)) run(call("DELETE", `/api/recipes/${form.id}`));
  }

  return (
    <main className="page">
      <form onSubmit={save}>
        <header className="bar">
          <h1>{form.id ? "Edit recipe" : "New recipe"}</h1>
        </header>
        <label>
          Name
          <input required maxLength={120} value={form.name} onChange={(e) => set("name", e.target.value)} />
        </label>
        <label>
          Servings
          <input
            type="number"
            inputMode="numeric"
            required
            min={1}
            max={20}
            value={form.servings}
            onChange={(e) => set("servings", Number(e.target.value))}
          />
        </label>
        <label className="check">
          <input type="checkbox" checked={form.weekly} onChange={(e) => set("weekly", e.target.checked)} />
          Weekly dinner
        </label>
        <p className="muted">For easy recipes on busy nights. Each week cooks two of these, taking turns.</p>
        <fieldset>
          <legend>Ingredients</legend>
          <p className="muted">Name each one the way you would search for it at AH, in Dutch if you can.</p>
          {form.ingredients.map((ingredient, n) => (
            <div className="ingredient" key={n}>
              <input
                aria-label="Ingredient"
                placeholder="kipdijfilet"
                maxLength={100}
                value={ingredient.item}
                onChange={(e) => setIngredient(n, "item", e.target.value)}
              />
              <input
                aria-label="Amount"
                placeholder="500 g"
                maxLength={40}
                value={ingredient.amount}
                onChange={(e) => setIngredient(n, "amount", e.target.value)}
              />
              <button
                className="icon"
                type="button"
                aria-label="Remove ingredient"
                onClick={() => set("ingredients", form.ingredients.filter((_, i) => i !== n))}
              >
                ×
              </button>
            </div>
          ))}
          <button
            className="link"
            type="button"
            onClick={() => set("ingredients", [...form.ingredients, { item: "", amount: "" }])}
          >
            Add ingredient
          </button>
        </fieldset>
        <label>
          Steps
          <textarea rows={8} maxLength={8000} value={form.steps} onChange={(e) => set("steps", e.target.value)} />
        </label>
        <label>
          Or a link to the recipe
          <input
            type="url"
            inputMode="url"
            placeholder="https://"
            maxLength={500}
            value={form.source}
            onChange={(e) => set("source", e.target.value)}
          />
        </label>
        <div className="actions">
          <button className="primary" type="submit" disabled={busy}>
            Save
          </button>
          <button type="button" disabled={busy} onClick={() => onDone(false)}>
            Cancel
          </button>
          {form.id && (
            <button className="danger" type="button" disabled={busy} onClick={remove}>
              Delete
            </button>
          )}
        </div>
      </form>
    </main>
  );
}

interface WeighIn {
  person: string;
  last: string | null;
  kg: number | null;
  fat: number | null;
  previous_kg: number | null;
  steps: number | null;
  height_cm: number | null;
  waist_cm: number | null;
}

interface HealthStatus {
  people: WeighIn[];
}

const WHEN: Intl.DateTimeFormatOptions = { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" };

function latest(p: WeighIn): string {
  if (!p.last || p.kg === null) return "no weigh-in yet";
  const parts = [`${p.kg.toFixed(1)} kg`];
  if (p.fat !== null) parts.push(`${p.fat.toFixed(1)}% body fat`);
  parts.push(new Date(p.last).toLocaleString([], WHEN));
  if (p.previous_kg !== null) {
    const change = p.kg - p.previous_kg;
    parts.push(`${change > 0 ? "+" : ""}${change.toFixed(1)} kg since the one before`);
  }
  if (p.steps !== null) parts.push(`${Math.round(p.steps).toLocaleString()} steps a day`);
  if (p.waist_cm !== null) parts.push(`waist ${p.waist_cm.toFixed(0)} cm`);
  if (p.height_cm !== null) parts.push(`${p.height_cm.toFixed(0)} cm tall`);
  return parts.join(" · ");
}

function WeighIns({ onBack, onFail }: { onBack: () => void; onFail: (e: unknown) => void }) {
  const [status, setStatus] = useState<HealthStatus | null>(null);
  const [person, setPerson] = useState("");
  const [made, setMade] = useState<{ person: string; token: string } | null>(null);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);

  function load() {
    call<HealthStatus>("GET", "/api/health").then(setStatus, onFail);
  }

  useEffect(load, []);

  function make(event: FormEvent) {
    event.preventDefault();
    setBusy(true);
    call<{ person: string; token: string }>("POST", "/api/health/token", { person: person.trim() })
      .then((got) => {
        setMade(got);
        setCopied(false);
        load();
      }, onFail)
      .finally(() => setBusy(false));
  }

  function copy() {
    if (made) navigator.clipboard.writeText(made.token).then(() => setCopied(true), () => setCopied(false));
  }

  return (
    <main className="page">
      <form onSubmit={make}>
        <header className="bar">
          <h1>Weigh-ins</h1>
          <button type="button" onClick={onBack}>
            Back
          </button>
        </header>
        <p className="muted">
          Your scale's app saves each weigh-in to Apple Health. A Shortcut on your phone sends the newest one here when
          you close the scale's app, and the meal plan sizes your food from it.
        </p>
        {status === null ? (
          <p className="muted">Loading...</p>
        ) : (
          <ul className="list">
            {status.people.map((p) => (
              <li key={p.person}>
                <span className="name">{p.person}</span>{" "}
                <span className="muted">{latest(p)}</span>
              </li>
            ))}
          </ul>
        )}
        <label>
          Whose phone is this?
          <input required maxLength={40} placeholder="First name" value={person} onChange={(e) => setPerson(e.target.value)} />
        </label>
        <div className="actions">
          <button className="primary" type="submit" disabled={busy || !person.trim()}>
            Make a token
          </button>
        </div>
        {made && (
          <>
            <p>
              The token for {made.person} shows only now. Making a new one stops this one working.
            </p>
            <p>
              <code className="token">{made.token}</code>
            </p>
            <div className="actions">
              <button type="button" onClick={copy}>
                {copied ? "Copied" : "Copy token"}
              </button>
            </div>
          </>
        )}
      </form>
    </main>
  );
}
