// What can change on a message after it was first shown: an edit, its document being
// deleted, a Talk card being filled in, or name tags once the care session is shared.
// Not the media URLs: every fetch signs new ones, and swapping them reloads the images.
const version = (msg) => JSON.stringify([
  msg.content,
  msg.updated_at ?? null,
  msg.document_id ?? null,
  msg.created_by?.user_id ?? null,
  msg.last_edited_by?.user_id ?? null,
  msg.message_metadata ?? null,
]);

/**
 * Bring the messages on screen in line with the newest page from the server, so that
 * messages sent, edited or removed somewhere else (another person, the same person's
 * phone) show up here.
 *
 * Within the stretch of conversation the page covers, the page is the truth: what's
 * missing from it was deleted ("Reset from here" deletes everything after a message).
 * Older messages the user paged in are outside it and stay. Temporary copies (string ids)
 * are dropped, so call this only when nothing is being sent.
 *
 * @param {Array} loaded - Messages on screen, oldest first
 * @param {Array} page - The server's newest messages, oldest first
 * @param {boolean} hasMore - Whether the server has older messages than the page
 * @returns {Array|null} The new list; `loaded` itself when nothing changed; null when the
 *   page doesn't reach back to anything on screen, so there is a gap and the caller has
 *   to reload
 */
export const syncWithLatestPage = (loaded, page, hasMore) => {
  const pageById = new Map(page.map((msg) => [msg.id, msg]));
  if (hasMore && !loaded.some((msg) => pageById.has(msg.id))) return null;
  const oldestInPage = hasMore ? Math.min(...pageById.keys()) : -Infinity;

  const kept = loaded.flatMap((msg) => {
    if (typeof msg.id !== 'number') return [];
    const fresh = pageById.get(msg.id);
    if (fresh) return [version(fresh) === version(msg) ? msg : fresh];
    return msg.id < oldestInPage ? [msg] : [];
  });
  const keptIds = new Set(kept.map((msg) => msg.id));
  const added = page.filter((msg) => !keptIds.has(msg.id));

  const unchanged = added.length === 0
    && kept.length === loaded.length
    && kept.every((msg, index) => msg === loaded[index]);
  return unchanged ? loaded : [...kept, ...added];
};
