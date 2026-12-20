export type Recipient = { name: string; email: string };

export function parseRecipients(input: string) {
  const recipients: Recipient[] = [];
  const errors: string[] = [];
  const seen = new Set<string>();
  for (const [i, line] of input.split(/\r?\n/).entries()) {
    if (!line.trim()) continue;
    // A comma after an address separates recipients. After a name it introduces the address.
    const parts = line.split(/[,;\t]/).flatMap(part => {
      const words = part.trim().split(/\s+/);
      return words.every(word => word.includes("@")) ? words : [part.trim()];
    });
    for (let j = 0; j < parts.length; j++) {
      if (!parts[j]) continue;
      const name = parts[j].includes("@") ? "" : parts[j++];
      const email = (parts[j] ?? "").toLowerCase();
      const local = email.split("@")[0];
      if (name.length > 80 || email.length > 254 || local.length > 64 ||
          local.startsWith(".") || local.endsWith(".") || local.includes("..") ||
          email.split("@")[1]?.split(".").some(label => label.startsWith("-") || label.endsWith("-") || label.length > 63) ||
          !/^[a-z0-9_%+.'-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}$/.test(email)) {
        errors.push(`Line ${i + 1} — check the name and email address.`);
      } else if (seen.has(email)) {
        errors.push(`Line ${i + 1} — duplicate address ${email}.`);
      } else {
        seen.add(email);
        recipients.push({ name, email });
      }
    }
  }
  if (recipients.length > 20) errors.push("Enter up to 20 recipients per batch.");
  return { recipients, errors };
}
