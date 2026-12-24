import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  computed,
  inject,
  input,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { finalize, switchMap } from 'rxjs';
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
  PlaylistSummary,
} from '../services/navidrome-api.service';

export type ImportPage = 'import' | 'review' | 'done';

interface ReviewRow extends ImportRow {
  choice: number;
  selected: boolean;
}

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
  imports: [FormsModule],
  templateUrl: './import-tab.component.html',
})
export class ImportTabComponent {
  private api = inject(NavidromeApi);
  private destroyRef = inject(DestroyRef);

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
  readonly filter = signal<MatchStatus | 'all'>('all');
  readonly filters: { id: MatchStatus | 'all'; label: string }[] = [
    { id: 'all', label: 'All' },
    { id: 'matched', label: 'Matched' },
    { id: 'uncertain', label: 'Uncertain' },
    { id: 'missing', label: 'Missing' },
  ];
  readonly shownRows = computed(() =>
    this.filter() === 'all'
      ? this.rows()
      : this.rows().filter((row) => row.status === this.filter()),
  );
  readonly missing = computed(() => this.rows().filter((row) => row.status === 'missing'));
  readonly counts = computed(() => {
    const counts = { matched: 0, uncertain: 0, missing: 0 };
    this.rows().forEach((row) => counts[row.status]++);
    return counts;
  });
  readonly selected = computed(() =>
    this.rows().filter((row) => row.selected && row.candidates[row.choice]),
  );
  readonly copyStatus = signal('');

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

  startImport() {
    const url = this.url.trim();
    if (!url || this.importing()) {
      return;
    }
    this.importError.set('');
    this.importing.set(true);
    this.api
      .startImport(url)
      .pipe(
        switchMap((job) => {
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
        this.job.set(job);
        this.rows.set(
          (job.rows ?? []).map((row) => ({
            ...row,
            choice: 0,
            selected: row.status === 'matched',
          })),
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

  startOver() {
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
    if (!job || this.creating()) {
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
