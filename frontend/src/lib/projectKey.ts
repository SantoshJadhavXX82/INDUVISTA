/**
 * Active-project storage key + header helper (Multi-Project Phase MP).
 *
 * Kept in its own dependency-free module so both the api client (lib/api.ts)
 * and the project context (lib/project.tsx) can read/write the active project
 * without an import cycle.
 *
 * The backend resolves the active project as: X-Project-Id header > the user's
 * persisted active_project_id > the Default Project. The frontend sends the
 * header on every request so the selected project scopes the whole app.
 */
export const PROJECT_KEY = "induvista:activeProjectId";

export function getActiveProjectId(): string | null {
  try {
    return window.localStorage.getItem(PROJECT_KEY);
  } catch {
    return null;
  }
}

export function projectHeader(): Record<string, string> {
  const id = getActiveProjectId();
  return id ? { "X-Project-Id": id } : {};
}
