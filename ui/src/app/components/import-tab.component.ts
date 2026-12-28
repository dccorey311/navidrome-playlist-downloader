import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  ElementRef,
  NgZone,
  computed,
  inject,
  input,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import {
  faCheckCircle,
  faCopy,
  faDownload,
  faFileExport,
  faRedoAlt,
  faTimesCircle,
  faTrashAlt,
  faUser,
} from '@fortawesome/free-solid-svg-icons';
import { Subscription, finalize, fromEvent, last, merge, switchMap, tap } from 'rxjs';
import { copyText, saveFile } from '../clipboard';
import { errorMessage } from '../error-message';
import { formatDuration } from '../pipes';
import {
  Candidate,
  CreatedPlaylist,
  ImportJob,
  ImportRow,
  MatchStatus,
  NavidromeApi,
  JobProgress,
  PlaylistSummary,
  Video,
  VideoMatch,
  VideoRef,
} from '../services/navidrome-api.service';
import { ImportTurnService } from '../services/import-turn.service';
import { ToastService } from '../services/toast.service';

export type ImportPage = 'import' | 'review' | 'done';
type Filter = MatchStatus | 'all' | 'unsure' | 'open';

interface ReviewRow extends ImportRow {
  choice: number;
  selected: boolean;
  /** Sent to the download queue. Says nothing about being in the library. */
  queued: boolean;
  /** What a search found, which of its choices is picked, and whether to download it. */
  video: VideoMatch | null;
  videoChoice: number;
  videoTicked: boolean;
}

const asReviewRow = (row: ImportRow): ReviewRow => ({
  ...row,
  choice: 0,
  selected: row.status === 'matched',
  queued: false,
  video: null,
  videoChoice: 0,
  videoTicked: false,
});

/** Not certainly in the library, and not sent to the download queue either. */
const isOpen = (row: ReviewRow) => row.status !== 'matched' && !row.queued;

/** The YouTube search found something, but somebody has to say whether it's the song. */
const isUnsure = (row: ReviewRow) => row.video?.status === 'uncertain' && !row.queued;

const subtitle = (...parts: string[]) => parts.filter(Boolean).join(' · ');

function csvCell(value: string): string {
  // The quote in front keeps a spreadsheet from running the text as a formula.
  const text = /^[=+\-@\t\r]/.test(value) ? `'${value}` : value;
  return `"${text.replace(/"/g, '""')}"`;
}

/** Paste a Spotify or YouTube Music playlist, review the matches, create the playlist. */
@Component({
  selector: 'app-import-tab',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [FormsModule, FontAwesomeModule],
  templateUrl: './import-tab.component.html',
  styleUrl: './import-tab.component.sass',
})
export class ImportTabComponent {
  private api = inject(NavidromeApi);
  private destroyRef = inject(DestroyRef);
  private toasts = inject(ToastService);
  readonly turn = inject(ImportTurnService);

  readonly faCheckCircle = faCheckCircle;
  readonly faCopy = faCopy;
  readonly faDownload = faDownload;
  readonly faFileExport = faFileExport;
  readonly faRedoAlt = faRedoAlt;
  readonly faTimesCircle = faTimesCircle;
  readonly faTrashAlt = faTrashAlt;
  readonly faUser = faUser;

  /** The page the address asks for; without anything to show there, the first one. */
  readonly page = input<ImportPage>('import');
  readonly shown = computed<ImportPage>(() => {
    if (this.page() === 'review' && this.job()) return 'review';
    if (this.page() === 'done' && this.created()) return 'done';
    return 'import';
  });

  url = '';
  readonly progress = signal<ImportJob | null>(null);
  readonly importing = signal(false);
  readonly importError = signal('');

  readonly job = signal<ImportJob | null>(null);
  readonly rows = signal<ReviewRow[]>([]);
  readonly filter = signal<Filter>('all');
  readonly filters = computed<{ id: Filter; label: string }[]>(() => [
    { id: 'all', label: 'All' },
    { id: 'matched', label: 'Matched' },
    { id: 'uncertain', label: 'Uncertain' },
    { id: 'missing', label: 'Missing' },
    ...(this.searched() ? [{ id: 'unsure' as const, label: 'Unsure on YouTube' }] : []),
    { id: 'open', label: 'Not downloaded' },
  ]);
  readonly shownRows = computed(() => {
    const filter = this.filter();
    if (filter === 'all') return this.rows();
    if (filter === 'open') return this.rows().filter(isOpen);
    if (filter === 'unsure') return this.rows().filter(isUnsure);
    return this.rows().filter((row) => row.status === filter);
  });
  readonly missing = computed(() => this.rows().filter((row) => row.status === 'missing'));
  readonly counts = computed(() => {
    const rows = this.rows();
    const counts = { all: rows.length, matched: 0, uncertain: 0, missing: 0, unsure: 0, open: 0 };
    rows.forEach((row) => {
      counts[row.status]++;
      counts.open += isOpen(row) ? 1 : 0;
      counts.unsure += isUnsure(row) ? 1 : 0;
    });
    return counts;
  });
  readonly selected = computed(() =>
    this.rows().filter((row) => row.selected && row.candidates[row.choice]),
  );
  readonly copyStatus = signal('');

  /** The missing songs that can still be sent to the queue, or looked up first. */
  readonly downloadable = computed(() =>
    this.missing().filter((row) => !row.queued && !row.video && (this.searches() || this.ownVideo(row))),
  );
  /** Whether the songs have to be found on YouTube first. */
  readonly searches = computed(() => this.job()?.source === 'spotify');
  readonly searching = signal<JobProgress | null>(null);
  readonly cancelling = signal(false);
  readonly searched = computed(() => {
    const found = this.rows().filter((row) => row.video);
    const count = (status: MatchStatus) => found.filter((row) => row.video!.status === status).length;
    return found.length
      ? { found: count('matched'), unsure: count('uncertain'), notFound: count('missing') }
      : null;
  });
  readonly picked = computed(() => this.rows().filter((row) => row.videoTicked && !row.queued));
  readonly queuedCount = computed(() => this.rows().filter((row) => row.queued).length);
  readonly checking = signal(false);
  readonly downloadNote = signal('');
  readonly downloadError = signal('');
  /** A search or another check of the job on screen. */
  private work = new Subscription();
  private matching?: Subscription;

  readonly name = signal('');
  readonly isPublic = signal(false);
  readonly onConflict = signal<'new' | 'append'>('new');
  private readonly ownPlaylists = signal<PlaylistSummary[]>([]);
  readonly conflict = computed(() => {
    const name = this.name().trim().toLowerCase();
    return this.ownPlaylists().find((p) => p.name.trim().toLowerCase() === name) ?? null;
  });
  readonly creating = signal(false);
  readonly createError = signal('');
  readonly created = signal<CreatedPlaylist | null>(null);
  readonly createdText = signal('');

  readonly progressPercent = computed(() => {
    const job = this.progress();
    return job?.total ? Math.round((job.done / job.total) * 100) : 0;
  });

  constructor() {
    // Reading and ticking keep the user's turn too. Outside Angular: most of these
    // events change nothing on the page.
    const page = inject<ElementRef<HTMLElement>>(ElementRef).nativeElement;
    inject(NgZone).runOutsideAngular(() =>
      merge(
        ...['pointerdown', 'keydown', 'wheel', 'touchmove'].map((name) =>
          fromEvent(page, name, { passive: true }),
        ),
      )
        .pipe(takeUntilDestroyed(this.destroyRef))
        .subscribe(() => this.turn.keep()),
    );
  }

  /** Let the next person in. The review stays, to go on with in a later turn. */
  finish() {
    this.turn.finish().subscribe({
      next: () => {
        this.matching?.unsubscribe();
        this.stopWork();
        location.hash = '#/import';
      },
      error: (err) => this.toasts.error(errorMessage(err)),
    });
  }

  startImport() {
    const url = this.url.trim();
    if (!url || this.importing() || this.turn.other()) {
      return;
    }
    this.importError.set('');
    this.importing.set(true);
    this.matching = this.api
      .startImport(url)
      .pipe(
        switchMap((job) => {
          this.turn.refresh();
          this.progress.set(job);
          return this.api.followImport(job.id);
        }),
        finalize(() => {
          this.importing.set(false);
          this.progress.set(null);
        }),
        takeUntilDestroyed(this.destroyRef),
      )
      .subscribe({
        next: (job) => {
          this.progress.set(job);
          if (job.state === 'error') {
            this.importError.set(job.error || 'The import failed.');
          } else if (job.state === 'done') {
            this.loadJob(job.id);
          }
        },
        error: (err) => this.importError.set(errorMessage(err)),
      });
  }

  private loadJob(id: string) {
    this.api.importJob(id).subscribe({
      next: (job) => {
        this.url = '';
        this.stopWork();
        this.job.set(job);
        this.rows.set(
          (job.rows ?? []).map(asReviewRow),
        );
        this.filter.set('all');
        this.copyStatus.set('');
        this.name.set(job.playlist_name || 'Imported playlist');
        this.isPublic.set(false);
        this.onConflict.set('new');
        this.createError.set('');
        this.refreshOwnPlaylists();
        location.hash = '#/review';
      },
      error: (err) => this.importError.set(errorMessage(err)),
    });
  }

  private stopWork() {
    this.work.unsubscribe();
    this.work = new Subscription();
    this.searching.set(null);
    this.checking.set(false);
    this.downloadNote.set('');
    this.downloadError.set('');
  }

  startOver() {
    this.stopWork();
    this.job.set(null);
    this.rows.set([]);
    location.hash = '#/import';
  }

  sourceLine(row: ReviewRow): string {
    const { artists, album, duration_ms } = row.source;
    return subtitle(artists.join(', '), album, formatDuration((duration_ms ?? 0) / 1000 || null));
  }

  matchLine(match: Candidate): string {
    return subtitle(match.artist, match.album, formatDuration(match.duration_s || null));
  }

  candidateLabel(match: Candidate): string {
    return `${match.title} · ${this.matchLine(match)} (${this.percent(match)})`;
  }

  percent(match: Candidate): string {
    return `${Math.round(match.score * 100)}%`;
  }

  select(row: ReviewRow, selected: boolean) {
    this.change((other) => other.index === row.index, { selected });
  }

  choose(row: ReviewRow, choice: string) {
    this.change((other) => other.index === row.index, { choice: Number(choice) });
  }

  selectAll(status: MatchStatus, selected: boolean) {
    this.change((row) => row.status === status, { selected });
  }

  // --- downloading what is missing ---

  /** The video a row of a YouTube playlist came from. */
  ownVideo(row: ReviewRow): string | null {
    return this.searches() ? null : row.source.source_id;
  }

  videoLine(video: Video): string {
    return subtitle(video.title, video.channel, formatDuration(video.duration_s));
  }

  /** YouTube: queue every missing song. Spotify: find them first, and download nothing yet. */
  downloadMissing() {
    if (this.searches()) {
      this.findVideos(this.downloadable());
    } else {
      this.download(this.downloadable());
    }
  }

  findVideos(rows: ReviewRow[]) {
    const job = this.job();
    if (!job || !rows.length || this.searching()) {
      return;
    }
    this.downloadError.set('');
    this.cancelling.set(false);
    this.searching.set({ id: '', state: 'searching', total: rows.length, done: 0, error: null });
    const sub = this.api
      .startSearch(
        job.id,
        rows.map((row) => row.index),
      )
      .pipe(
        switchMap(() => this.api.followSearch(job.id)),
        tap((progress) => this.searching.set(progress)),
        last(),
        switchMap(() => this.api.search(job.id)),
        finalize(() => this.searching.set(null)),
      )
      .subscribe({
        next: (search) => {
          const asked = new Set(rows.map((row) => row.index));
          const results = new Map(search.results.map((result) => [result.index, result]));
          this.rows.update((all) =>
            all.map((row) => {
              const video = results.get(row.index);
              return video && asked.has(row.index)
                ? { ...row, video, videoChoice: 0, videoTicked: video.status === 'matched' }
                : row;
            }),
          );
          this.downloadError.set(search.error ?? '');
        },
        error: (err) => this.downloadError.set(errorMessage(err)),
      });
    this.work.add(sub);
  }

  cancelSearch() {
    this.cancelling.set(true);
    this.api.cancelSearch(this.job()!.id).subscribe({
      error: (err) => {
        this.cancelling.set(false);
        this.downloadError.set(errorMessage(err));
      },
    });
  }

  tickVideo(row: ReviewRow, videoTicked: boolean) {
    this.change((other) => other.index === row.index, { videoTicked });
  }

  /** Picking a video means wanting it. */
  chooseVideo(row: ReviewRow, videoChoice: number) {
    this.change((other) => other.index === row.index, { videoChoice, videoTicked: true });
  }

  download(rows: ReviewRow[]) {
    const job = this.job();
    const songs: VideoRef[] = rows.flatMap((row) => {
      const id = this.ownVideo(row) ?? row.video?.choices[row.videoChoice]?.id;
      return id ? [{ index: row.index, video_id: id }] : [];
    });
    if (!job || !songs.length) {
      return;
    }
    const sent = new Set(songs.map((song) => song.index));
    const mark = (queued: boolean) => this.change((row) => sent.has(row.index), { queued });
    // At once, so that a second press can't send them again.
    mark(true);
    this.downloadError.set('');
    this.api.download(job.id, songs).subscribe({
      next: ({ queued }) =>
        this.downloadNote.set(
          `${queued} ${queued === 1 ? 'song is' : 'songs are'} being added to the Download tab.`,
        ),
      error: (err) => {
        mark(false);
        this.downloadError.set(errorMessage(err));
      },
    });
  }

  /** Match again what had no certain match, keeping every choice made so far. */
  checkAgain() {
    const job = this.job();
    if (!job || this.checking()) {
      return;
    }
    this.checking.set(true);
    this.downloadError.set('');
    const sub = this.api
      .checkAgain(job.id)
      .pipe(
        switchMap(() => this.api.followImport(job.id)),
        last(),
        switchMap(() => this.api.importJob(job.id)),
        finalize(() => this.checking.set(false)),
      )
      .subscribe({
        next: (checked) => {
          const now = new Map((checked.rows ?? []).map((row) => [row.index, row]));
          let added = 0;
          this.rows.update((rows) =>
            rows.map((row) => {
              const next = this.keepChoices(row, now.get(row.index));
              added += row.status !== 'matched' && next.status === 'matched' ? 1 : 0;
              return next;
            }),
          );
          this.downloadError.set(checked.error ?? '');
          if (!checked.error) {
            this.downloadNote.set(
              added
                ? `${added} more ${added === 1 ? 'song is' : 'songs are'} in the library now.`
                : 'No new matches yet.',
            );
          }
        },
        error: (err) => this.downloadError.set(errorMessage(err)),
      });
    this.work.add(sub);
  }

  private keepChoices(row: ReviewRow, checked: ImportRow | undefined): ReviewRow {
    if (!checked || row.status === 'matched') {
      return row;
    }
    const chosen = row.candidates[row.choice]?.id;
    const choice = checked.candidates.findIndex((candidate) => candidate.id === chosen);
    const kept = row.selected && choice >= 0;
    return {
      ...row,
      ...checked,
      choice: kept || checked.status !== 'matched' ? Math.max(choice, 0) : 0,
      selected: kept || checked.status === 'matched',
    };
  }

  private change(which: (row: ReviewRow) => boolean, change: Partial<ReviewRow>) {
    this.rows.update((rows) => rows.map((row) => (which(row) ? { ...row, ...change } : row)));
  }

  private refreshOwnPlaylists() {
    this.api.playlists().subscribe({
      next: (playlists) => this.ownPlaylists.set(playlists),
      error: () => this.ownPlaylists.set([]),
    });
  }

  create() {
    const job = this.job();
    const name = this.name().trim();
    if (!job || this.creating() || this.checking() || !this.selected().length) {
      return;
    }
    if (!name) {
      this.createError.set('Please enter a playlist name.');
      return;
    }
    const append = this.onConflict() === 'append' ? this.conflict() : null;
    this.createError.set('');
    this.creating.set(true);
    this.api
      .createPlaylist(job.id, {
        name,
        song_ids: this.selected().map((row) => row.candidates[row.choice].id),
        public: this.isPublic(),
        append_to: append?.id ?? null,
      })
      .pipe(finalize(() => this.creating.set(false)))
      .subscribe({
        next: (created) => {
          this.created.set(created);
          this.createdText.set(
            append
              ? `Added ${created.added} tracks to "${created.name}".`
              : `Created "${created.name}" with ${created.added} tracks.`,
          );
          this.refreshOwnPlaylists();
          location.hash = '#/done';
        },
        error: (err) => this.createError.set(errorMessage(err)),
      });
  }

  missingLine(row: ReviewRow, dash = '–'): string {
    const { artists, title, album } = row.source;
    return `${artists.join(', ')} ${dash} ${title}${album ? ` (${album})` : ''}`;
  }

  copyMissing() {
    copyText(
      this.missing()
        .map((row) => this.missingLine(row, '-'))
        .join('\n'),
    ).then(
      () => this.copyStatus.set('Copied.'),
      () => this.copyStatus.set('Copy failed; select the list manually.'),
    );
  }

  downloadCsv() {
    const lines = [
      ['title', 'artists', 'album'],
      ...this.missing().map(({ source }) => [
        source.title,
        source.artists.join(', '),
        source.album,
      ]),
    ].map((cells) => cells.map((cell) => csvCell(cell ?? '')).join(','));
    saveFile('missing-tracks.csv', `${lines.join('\r\n')}\r\n`, 'text/csv;charset=utf-8');
  }
}
