// What kind of work a tool call is, as one word from a fixed list: a Live Activity's step on the
// public route says this much and never the tool's name (PROTOCOL.md, Live Activities). The Hermes
// plugin keeps the same table (`hermes/activity.py`), and `test-vectors/step-kinds.json` checks both.
export type StepKind = "command" | "read" | "edit" | "search" | "browse" | "helper" | "plan" | "tool";

const kinds: Record<Exclude<StepKind, "tool">, string[]> = {
  command: ["exec", "bash", "shell", "terminal", "process", "execcommand", "executecode", "codeexecution"],
  read: ["read", "readfile", "filefetch", "pdf", "viewimage", "visionanalyze", "ls", "dirlist", "dirfetch"],
  edit: ["write", "edit", "multiedit", "applypatch", "patch", "writefile", "filewrite", "notebookedit"],
  search: ["websearch", "xsearch", "sessionssearch", "sessionsearch", "skillssearch", "deepresearch", "searchfiles", "grep", "glob", "find", "memorysearch"],
  browse: ["webfetch", "webextract", "browser"],
  helper: ["sessionsspawn", "subagents", "spawnagent", "delegatetask", "task"],
  plan: ["progresscard", "updateplan", "todowrite", "todo"],
};
const byName = new Map(Object.entries(kinds).flatMap(([kind, names]) => names.map(name => [name, kind as StepKind])));

/** The step a call to `name` is, or undefined when it isn't one: `message` sends to a channel. */
export function stepKind(name: unknown): StepKind | undefined {
  if (typeof name !== "string") return undefined;
  const key = name.replace(/^mcp__.+?__/u, "").toLowerCase().replace(/[_-]/gu, "");
  if (!key || key === "message") return undefined;
  return byName.get(key) ?? (key.startsWith("browser") ? "browse" : "tool");
}
