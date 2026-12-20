import { expect, test } from "vitest";
import { parseRecipients } from "./bulkRecipients";

test("named, spreadsheet and email-only recipients", () => {
  expect(parseRecipients(" Ann Lee, ANN@example.org\r\n\nBo\tb@example.org\nc@example.org, d@example.org")).toEqual({
    recipients: [
      { name: "Ann Lee", email: "ann@example.org" }, { name: "Bo", email: "b@example.org" },
      { name: "", email: "c@example.org" }, { name: "", email: "d@example.org" },
    ], errors: [],
  });
});

test("duplicates, invalid lines and too many recipients block sending", () => {
  expect(parseRecipients("a@example.org\nB,A@example.org\nbad\n@bad").errors).toHaveLength(3);
  const emails = Array.from({ length: 21 }, (_, i) => `a${i}@example.org`);
  expect(parseRecipients(emails.join(",")).errors).toHaveLength(1);
  expect(parseRecipients(emails.slice(1).join(",")).errors).toEqual([]);
});

test("space-separated lists and malformed addresses", () => {
  expect(parseRecipients("a@example.org  b@example.org").recipients).toHaveLength(2);
  expect(parseRecipients("a..b@example.org, c@-example.org, d.@example.org").errors).toHaveLength(3);
});
