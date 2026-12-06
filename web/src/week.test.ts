import { describe, expect, it } from "vitest";

import { localISO, shared, startDay, type Week } from "./Week";

const week = {
  monday: "2026-12-07",
  days: ["07", "08", "09", "10", "11", "12", "13"].map((d) => ({ date: `2026-12-${d}` })),
} as unknown as Week;

describe("This week", () => {
  it("opens on today inside the week, else on its Monday", () => {
    expect(startDay(week, "2026-12-09")).toBe("2026-12-09");
    expect(startDay(week, "2026-12-05")).toBe("2026-12-07");
    expect(startDay(week, "2026-12-14")).toBe("2026-12-07");
  });

  it("dates days in the phone's own time zone", () => {
    expect(localISO(new Date(2026, 11, 7, 23, 59))).toBe("2026-12-07");
    expect(localISO(new Date(2027, 0, 1, 0, 1))).toBe("2027-01-01");
  });

  it("shows a meal once when everyone eats the same", () => {
    const portion = (name: string, text: string) => ({ name, text, kcal: 500, protein: 30 });
    expect(shared({ meal: "Dinner", people: [portion("A", "Chilli"), portion("B", "Chilli")] })).toBe(true);
    expect(shared({ meal: "Lunch", people: [portion("A", "Eggs"), portion("B", "Wraps")] })).toBe(false);
    expect(shared({ meal: "Lunch", people: [portion("A", "Eggs")] })).toBe(false);
  });
});
