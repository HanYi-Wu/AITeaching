import { saveStudentAnswers, type StudentAnswerImage } from "../../../platform/auth";
import { sameImages } from "./studentImageDraft";

type Images = Record<string, StudentAnswerImage[]>;
type Text = Record<string, string>;
type Item = { question_id: string; answer: string; images?: StudentAnswerImage[] };

/** One queue per open attempt. A lost ACK must be resolved before diffing newer edits. */
export function draftTransport(id: string, initial: number, text: Text, images: Images) {
  const confirmed = { ...text };
  const photos = { ...images };
  let revision = initial;
  let uncertain: Item[] | undefined;
  let tail = Promise.resolve();
  let conflict: Error | undefined;

  async function sync(answers: Text, pictures: Images, current: () => boolean,
    progress: (remaining: number) => void) {
    const send = async (items: Item[]) => {
      if (!current()) throw new Error("答卷已切换");
      if (conflict) throw conflict;
      uncertain = items;
      let response;
      try {
        response = await saveStudentAnswers(id, items, revision);
      } catch (err) {
        if (err instanceof Error && "status" in err) {
          if (err.status === 409) conflict = err;
          // A rejected body cannot have committed. Let a replacement photo through.
          if ([400, 413, 415, 422].includes(Number(err.status))) uncertain = undefined;
        }
        throw err;
      }
      if (response.draft_revision !== revision + 1) throw new Error("未确认答卷版本，请重新打开核对。");
      revision++;
      uncertain = undefined;
      for (const item of items) {
        confirmed[item.question_id] = item.answer;
        if (item.images) photos[item.question_id] = item.images;
      }
    };
    if (uncertain) await send(uncertain);
    const ids = new Set([...Object.keys(confirmed), ...Object.keys(answers),
      ...Object.keys(photos), ...Object.keys(pictures)]);
    const changed = [...ids].filter(key => !sameImages(pictures[key], photos[key]));
    if (current()) progress(changed.length);
    let batch: Item[] = [];
    let bytes = 0;
    for (const key of ids) {
      const answer = answers[key] ?? "";
      if (answer === (confirmed[key] ?? "")) continue;
      const item = { question_id: key, answer };
      const size = new TextEncoder().encode(JSON.stringify(item)).byteLength;
      if (batch.length && (batch.length === 200 || bytes + size > 1_000_000)) {
        await send(batch);
        batch = [];
        bytes = 0;
      }
      batch.push(item);
      bytes += size;
    }
    if (batch.length) await send(batch);
    for (const [index, key] of changed.entries()) {
      await send([{ question_id: key, answer: answers[key] ?? "", images: pictures[key] ?? [] }]);
      if (current()) progress(changed.length - index - 1);
    }
    return revision;
  }

  return {
    get revision() { return revision; },
    async prepareSubmit(answers: Text, pictures: Images, current: () => boolean,
      progress: (remaining: number) => void, atomic: boolean) {
      // Never overtake a pending save or guess whether a lost ACK was committed.
      await tail;
      if (!current()) throw new Error("答卷已切换");
      if (conflict) throw conflict;
      const keys = new Set([...Object.keys(photos), ...Object.keys(pictures)]);
      if (atomic && !uncertain && [...keys].every(key => sameImages(photos[key], pictures[key]))) {
        const delta = [...new Set([...Object.keys(answers), ...Object.keys(confirmed)])]
          .filter(key => (answers[key] ?? "") !== (confirmed[key] ?? ""))
          .map(key => ({question_id: key, answer: answers[key] ?? ""}));
        if (!delta.length) return {base_revision: revision};
        if (delta.length <= 200 && new TextEncoder().encode(JSON.stringify(delta)).length <= 1_000_000)
          return {base_revision: revision, answers: delta};
      }
      return {base_revision: await this.flush(answers, pictures, current, progress)};
    },
    flush(...args: Parameters<typeof sync>) {
      const next = tail.then(() => sync(...args));
      tail = next.then(() => {}, () => {});
      return next;
    },
  };
}
