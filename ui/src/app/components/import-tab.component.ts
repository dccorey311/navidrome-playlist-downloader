import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  ElementRef,
  NgZone,
  computed,
  effect,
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
import { EMPTY, Observable, Subscription, finalize, fromEvent, last, merge, of, switchMap, tap } from 'rxjs';
import { copyText, saveFile } from '../clipboard';
import { errorMessage } from '../error-message';
import { formatDuration } from '../pipes';
import { RowChoices, forgetChoices, saveChoices, savedChoices } from '../review-choices';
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
  VideoSearch,
  running,
} from '../services/navidrome-api.service';
import { DownloadsService } from '../services/downloads.service';
import { ImportTurnService } from '../services/import-turn.service';
import { ToastService } from '../services/toast.service';

export type ImportPage = 'import' | 'review' | 'done';
type Filter = MatchStatus | 'all' | 'unsure' | 'failed' | 'open';

interface ReviewRow extends ImportRow, RowChoices {
  /** The video that was sent to the download queue. Says nothing about being in the library. */
  sent: string | null;
  /** Being sent at this moment. */
  sending: boolean;
  /** What a search found; `videoChoice` is which of its choices is picked (-1: none). */
  video: VideoMatch | null;
}

/** How far the download of a song is. */
interface Sent {
  failed: boolean;
  text: string;
}

const withVideo = (row: ReviewRow, video: VideoMatch): ReviewRow => ({
  ...row,
  video,
  videoChoice: video.choices.findIndex((choice) => !choice.problem),
  videoTicked: video.status === 'matched' && !row.sent,
});

function asReviewRow(row: ImportRow, sent: string | undefined, video: VideoMatch | undefined) {
  const fresh: ReviewRow = {
    ...row,
    choice: 0,
    selected: row.status === 'matched',
    sent: sent ?? null,
    sending: false,
    video: null,
    videoChoice: -1,
    videoTicked: false,
  };
  return video ? withVideo(fresh, video) : fresh;
}

/** Whether a video is picked that can be downloaded. */
const hasVideo = (row: ReviewRow) => !!row.video?.choices[row.videoChoice];

const isSame = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b);

const watchUrl = (id: string) => `https://www.youtube.com/watch?v=${id}`;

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
  private downloads = inject(DownloadsService);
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
    ...(this.counts().failed ? [{ id: 'failed' as const, label: 'Download failed' }] : []),
    { id: 'open', label: 'Not downloaded' },
  ]);
  readonly shownRows = computed(() => {
    const filter = this.filter();
    if (filter === 'all') return this.rows();
    if (filter === 'open') return this.rows().filter((row) => this.isOpen(row));
    if (filter === 'unsure') return this.rows().filter((row) => this.isUnsure(row));
    if (filter === 'failed') return this.rows().filter((row) => this.hasFailed(row));
    return this.rows().filter((row) => row.status === filter);
  });
  readonly missing = computed(() => this.rows().filter((row) => row.status === 'missing'));
  readonly counts = computed(() => {
    const rows = this.rows();
    const counts = {
      all: rows.length, matched: 0, uncertain: 0, missing: 0, unsure: 0, failed: 0, open: 0,
    };
    rows.forEach((row) => {
      counts[row.status]++;
      counts.open += this.isOpen(row) ? 1 : 0;
      counts.unsure += this.isUnsure(row) ? 1 : 0;
      counts.failed += this.hasFailed(row) ? 1 : 0;
    });
    return counts;
  });
  readonly selected = computed(() =>
    this.rows().filter((row) => row.selected && row.candidates[row.choice]),
  );
  readonly copyStatus = signal('');

  /** The missing songs that are still to be looked up on YouTube. */
  readonly downloadable = computed(() =>
    this.missing().filter((row) => !row.sent && (!row.video || row.video.status === 'unchecked')),
  );
  readonly searching = signal<JobProgress | null>(null);
  readonly cancelling = signal(false);
  readonly searched = computed(() => {
    const found = this.rows().filter((row) => row.video);
    const count = (status: VideoMatch['status']) =>
      found.filter((row) => this.searchResult(row) === status).length;
    return found.length
      ? {
          found: count('matched'),
          unsure: count('uncertain'),
          notFound: count('missing'),
          unchecked: count('unchecked'),
        }
      : null;
  });
  readonly picked = computed(() =>
    this.rows().filter((row) => row.videoTicked && hasVideo(row) && !this.isOnItsWay(row)),
  );
  /** Counts up with every change in the download lists, which aren't signals. */
  private readonly listsChanged = signal(0);
  /** How far the songs are that were sent to the download queue, by the row's index. */
  readonly sent = computed(() => {
    this.listsChanged();
    return new Map(
      this.rows().flatMap((row) =>
        row.sent && row.status !== 'matched' ? [[row.index, this.progressOf(row.sent)]] : [],
      ),
    );
  });
  readonly sentCount = computed(() => this.sent().size);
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
    merge(this.downloads.queueChanged, this.downloads.doneChanged, this.downloads.updated)
      .pipe(takeUntilDestroyed())
      .subscribe(() => this.listsChanged.update((count) => count + 1));
    effect(() => {
      const job = this.job();
      if (job) {
        saveChoices(job.id, this.rows(), {
          name: this.name(),
          isPublic: this.isPublic(),
          onConflict: this.onConflict(),
        });
      }
    });
    this.resume();
  }

  /** Bring back the review from before a new login, or from another device. */
  private resume() {
    this.api
      .currentImport()
      .pipe(
        switchMap(({ id }) => (id ? this.api.importJob(id) : EMPTY)),
        takeUntilDestroyed(),
      )
      .subscribe({
        next: (job) => {
          if (this.job() || this.importing()) {
            return;
          }
          if (running(job)) {
            this.follow(of(job));
          } else if (job.state === 'done') {
            this.show(job);
          }
        },
        // Without it there is just no review to go back to.
        error: () => undefined,
      });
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
    this.follow(this.api.startImport(url));
  }

  private follow(started: Observable<ImportJob>) {
    this.importError.set('');
    this.importing.set(true);
    this.matching = started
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
        this.show(job);
        location.hash = '#/review';
      },
      error: (err) => this.importError.set(errorMessage(err)),
    });
  }

  private show(job: ImportJob) {
    this.stopWork();
    const before = savedChoices(job.id);
    const found = new Map(job.search?.results.map((result) => [result.index, result]));
    this.job.set(job);
    this.rows.set(
      (job.rows ?? [])
        .map((row) => asReviewRow(row, job.downloads?.[row.index], found.get(row.index)))
        .map((row) => ({ ...row, ...before?.pick(row) })),
    );
    this.filter.set('all');
    this.copyStatus.set('');
    this.name.set(before?.playlist.name ?? (job.playlist_name || 'Imported playlist'));
    this.isPublic.set(before?.playlist.isPublic ?? false);
    this.onConflict.set(before?.playlist.onConflict ?? 'new');
    this.createError.set('');
    this.refreshOwnPlaylists();
    if (job.search && running(job.search)) {
      this.followSearch(job.id, of(job.search), null);
    } else {
      this.downloadError.set(job.search?.error ?? '');
    }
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
    forgetChoices();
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

  /** On its way to the library, so that it must not be sent again. */
  isOnItsWay(row: ReviewRow): boolean {
    return row.sending || (!!row.sent && !this.hasFailed(row));
  }

  hasFailed(row: ReviewRow): boolean {
    return !row.sending && !!this.sent().get(row.index)?.failed;
  }

  /** Not certainly in the library, and not on its way there either. */
  private isOpen(row: ReviewRow): boolean {
    return row.status !== 'matched' && !this.isOnItsWay(row);
  }

  /** YouTube has something, but somebody has to say whether it's the song. */
  private isUnsure(row: ReviewRow): boolean {
    return !!row.video && this.searchResult(row) === 'uncertain' && this.isOpen(row);
  }

  /** Songs that YouTube only has without an album or cover are as good as not found. */
  searchResult(row: ReviewRow): VideoMatch['status'] {
    const status = row.video!.status;
    return status === 'uncertain' && !hasVideo(row) ? 'missing' : status;
  }

  readonly hasVideo = hasVideo;
  readonly videoStatus = {
    matched: 'found',
    uncertain: 'unsure',
    missing: 'not found',
    unchecked: 'not checked',
  };

  private progressOf(videoId: string): Sent {
    const url = watchUrl(videoId);
    const waiting = this.downloads.queue.get(url);
    if (waiting) {
      const percent = waiting.status === 'downloading' ? Math.round(waiting.percent ?? 0) : 0;
      const text = waiting.status === 'queued' ? 'Waiting to be downloaded' : 'Downloading…';
      return { failed: false, text: percent ? `Downloading… ${percent}%` : text };
    }
    const done = this.downloads.done.get(url);
    if (done?.status === 'error') {
      const reason = done.msg || done.error || 'The download stopped without giving a reason.';
      return { failed: true, text: reason.startsWith('Held back') ? reason : `Failed: ${reason}` };
    }
    return {
      failed: false,
      text: done ? 'Downloaded. It is being sorted into your library.' : 'Sent to the Download tab',
    };
  }

  videoLine(video: Video): string {
    return subtitle(video.title, video.channel, formatDuration(video.duration_s));
  }

  /** Look the missing songs up. Downloads nothing yet. */
  findMissing() {
    this.findVideos(this.downloadable());
  }

  findVideos(rows: ReviewRow[]) {
    const job = this.job();
    if (!job || !rows.length || this.searching()) {
      return;
    }
    this.downloadError.set('');
    this.downloadNote.set('');
    this.cancelling.set(false);
    this.searching.set({ id: '', state: 'searching', total: rows.length, done: 0, error: null });
    const asked = rows.map((row) => row.index);
    this.followSearch(job.id, this.api.startSearch(job.id, asked), new Set(asked));
  }

  /** Shows a search until it ends, then what it found for the rows that were *asked* for. */
  private followSearch(
    jobId: string,
    started: Observable<VideoSearch>,
    asked: Set<number> | null,
  ) {
    const sub = started
      .pipe(
        switchMap(() => this.api.followSearch(jobId)),
        tap((progress) => this.searching.set(progress)),
        last(),
        switchMap(() => this.api.search(jobId)),
        finalize(() => this.searching.set(null)),
      )
      .subscribe({
        next: (search) => {
          const results = new Map(search.results.map((result) => [result.index, result]));
          this.rows.update((all) =>
            all.map((row) => {
              const video = results.get(row.index);
              // What was there already may have been picked from since.
              const isNew = asked?.has(row.index) ?? !isSame(row.video, video);
              return video && isNew ? withVideo(row, video) : row;
            }),
          );
          this.downloadError.set(search.error ?? '');
          if (search.stopped) {
            this.downloadNote.set(
              `The search was stopped after ${search.done} of ${search.total} songs.`,
            );
          }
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
      const id = row.video?.choices[row.videoChoice]?.id;
      return id ? [{ index: row.index, video_id: id }] : [];
    });
    if (!job || !songs.length) {
      return;
    }
    const ids = new Map(songs.map((song) => [song.index, song.video_id]));
    const mark = (change: (row: ReviewRow) => Partial<ReviewRow>) =>
      this.rows.update((all) =>
        all.map((row) => (ids.has(row.index) ? { ...row, ...change(row) } : row)),
      );
    // At once, so that a second press can't send them again.
    mark(() => ({ sending: true }));
    this.downloadError.set('');
    this.api.download(job.id, songs).subscribe({
      next: ({ queued }) => {
        mark((row) => ({ sending: false, sent: ids.get(row.index)!, videoTicked: false }));
        this.downloadNote.set(
          `${queued} ${queued === 1 ? 'song was' : 'songs were'} added to the Download tab.`,
        );
      },
      error: (err) => {
        mark(() => ({ sending: false }));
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

  /** Why a song isn't on its way to the library. */
  reason(row: ReviewRow): string {
    const sent = this.sent().get(row.index);
    return sent ? sent.text : (row.video?.reason ?? '');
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
      ['title', 'artists', 'album', 'note'],
      ...this.missing().map((row) => [
        row.source.title,
        row.source.artists.join(', '),
        row.source.album,
        this.reason(row),
      ]),
    ].map((cells) => cells.map((cell) => csvCell(cell ?? '')).join(','));
    saveFile('missing-tracks.csv', `${lines.join('\r\n')}\r\n`, 'text/csv;charset=utf-8');
  }
}
