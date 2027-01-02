import { ImportRow, VideoMatch } from './services/navidrome-api.service';

/** What the user picks in a row of a review. */
export interface RowChoices {
  choice: number;
  selected: boolean;
  videoChoice: number;
  videoTicked: boolean;
}

/** What the user enters for the playlist. */
export interface PlaylistChoices {
  name: string;
  isPublic: boolean;
  onConflict: 'new' | 'append';
}

type Row = ImportRow & RowChoices & { sent: string | null; video: VideoMatch | null };

interface Saved extends PlaylistChoices {
  job: string;
  rows: Record<number, { status: string; match?: string; selected: boolean; video?: string; ticked: boolean }>;
}

const KEY = 'review_choices';

/**
 * The server keeps the review, but only the page knows what was picked in it. A login that ends,
 * a reload for a new version, or a phone that drops a page in the background must not lose that.
 */
export function saveChoices(job: string, rows: Row[], playlist: PlaylistChoices): void {
  const saved: Saved = {
    ...playlist,
    job,
    rows: Object.fromEntries(
      rows.map((row) => [
        row.index,
        {
          status: row.status,
          match: row.candidates[row.choice]?.id,
          selected: row.selected,
          video: row.video?.choices[row.videoChoice]?.id,
          ticked: row.videoTicked,
        },
      ]),
    ),
  };
  try {
    sessionStorage.setItem(KEY, JSON.stringify(saved));
  } catch {
    // Without storage the choices last as long as the page.
  }
}

export function forgetChoices(): void {
  try {
    sessionStorage.removeItem(KEY);
  } catch {
    // Nothing was kept either.
  }
}

/** What was picked in the review of *job* before, as far as it still fits the rows. */
export function savedChoices(job: string): {
  playlist: PlaylistChoices;
  pick: (row: Row) => Partial<RowChoices>;
} | null {
  let saved: Saved | null;
  try {
    saved = JSON.parse(sessionStorage.getItem(KEY) ?? 'null');
  } catch {
    return null;
  }
  if (saved?.job !== job) {
    return null;
  }
  const { name, isPublic, onConflict, rows } = saved;
  const pick = (row: Row) => {
    const before = rows[row.index];
    const picked: Partial<RowChoices> = {};
    const choice = row.candidates.findIndex((candidate) => candidate.id === before?.match);
    if (choice >= 0 && row.status === before.status) {
      Object.assign(picked, { choice, selected: before.selected });
    }
    const videoChoice = row.video?.choices.findIndex((video) => video.id === before?.video) ?? -1;
    if (videoChoice >= 0) {
      Object.assign(picked, { videoChoice, videoTicked: before.ticked && !row.sent });
    }
    return picked;
  };
  return { playlist: { name, isPublic, onConflict }, pick };
}
