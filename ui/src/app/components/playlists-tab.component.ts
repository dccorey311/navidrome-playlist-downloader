import {
  ChangeDetectionStrategy,
  Component,
  DestroyRef,
  computed,
  effect,
  inject,
  input,
  signal,
  untracked,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import {
  faCheckCircle,
  faChevronRight,
  faTimesCircle,
  faTrashAlt,
} from '@fortawesome/free-solid-svg-icons';
import { Observable, Subscription, tap } from 'rxjs';
import { errorMessage } from '../error-message';
import { formatDuration } from '../pipes';
import {
  NavidromeApi,
  PlaylistDetail,
  PlaylistSummary,
  PlaylistTrack,
} from '../services/navidrome-api.service';

/** The user's own Navidrome playlists: the list, or one of them to edit. */
@Component({
  selector: 'app-playlists-tab',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [FontAwesomeModule],
  templateUrl: './playlists-tab.component.html',
  styleUrl: './playlists-tab.component.sass',
})
export class PlaylistsTabComponent {
  private api = inject(NavidromeApi);
  private destroyRef = inject(DestroyRef);

  readonly faCheckCircle = faCheckCircle;
  readonly faChevronRight = faChevronRight;
  readonly faTimesCircle = faTimesCircle;
  readonly faTrashAlt = faTrashAlt;

  /** The playlist to open; null for the list. */
  readonly playlistId = input<string | null>(null);

  readonly playlists = signal<PlaylistSummary[] | null>(null);
  readonly detail = signal<PlaylistDetail | null>(null);
  /** Positions of the ticked songs. */
  readonly ticked = signal<ReadonlySet<number>>(new Set());
  readonly reordered = signal(false);
  readonly error = signal('');
  readonly totalDuration = computed(() =>
    this.duration(this.detail()?.tracks.reduce((sum, track) => sum + track.duration_s, 0) ?? 0),
  );
  private loading?: Subscription;

  constructor() {
    effect(() => {
      const id = this.playlistId();
      untracked(() => {
        this.playlists.set(null);
        this.detail.set(null);
        this.load(id);
      });
    });
  }

  private load(id: string | null) {
    this.error.set('');
    this.loading?.unsubscribe();
    const fail = (err: unknown) => this.error.set(errorMessage(err));
    const here = <T>(source: Observable<T>) => source.pipe(takeUntilDestroyed(this.destroyRef));
    this.loading =
      id === null
        ? here(this.api.playlists()).subscribe({ next: (all) => this.playlists.set(all), error: fail })
        : here(this.api.playlist(id)).subscribe({ next: (one) => this.show(one), error: fail });
  }

  private show(playlist: PlaylistDetail) {
    this.detail.set(playlist);
    this.ticked.set(new Set());
    this.reordered.set(false);
  }

  link(playlist: PlaylistSummary): string {
    return `#/playlists/${encodeURIComponent(playlist.id)}`;
  }

  duration(seconds: number): string {
    return formatDuration(seconds || null) || '0:00';
  }

  trackLine(track: PlaylistTrack): string {
    return [track.artist, track.album, formatDuration(track.duration_s || null)]
      .filter(Boolean)
      .join(' · ');
  }

  tick(position: number, on: boolean) {
    this.ticked.update((ticked) => {
      const next = new Set(ticked);
      if (on) {
        next.add(position);
      } else {
        next.delete(position);
      }
      return next;
    });
  }

  move(position: number, by: 1 | -1) {
    const playlist = this.detail();
    const target = position + by;
    if (!playlist || target < 0 || target >= playlist.tracks.length) {
      return;
    }
    const tracks = [...playlist.tracks];
    [tracks[position], tracks[target]] = [tracks[target], tracks[position]];
    this.detail.set({ ...playlist, tracks });
    this.ticked.set(new Set());
    this.reordered.set(true);
  }

  rename(name: string) {
    if (!name.trim()) {
      this.error.set('Please enter a name.');
      return;
    }
    this.update({ name: name.trim() });
  }

  setPublic(isPublic: boolean) {
    this.update({ public: isPublic });
  }

  private update(change: { name?: string; public?: boolean }) {
    this.act((id) => this.api.updatePlaylist(id, change), change);
  }

  removeTicked() {
    const tracks = this.detail()?.tracks ?? [];
    const ticked = this.ticked();
    if (!ticked.size) {
      return;
    }
    const entries = [...ticked].map((position) => ({
      index: tracks[position].index,
      id: tracks[position].id,
    }));
    // At once, so that a second press can't remove the songs that move up.
    this.ticked.set(new Set());
    this.act((id) =>
      this.api.removeTracks(id, entries).pipe(tap({ error: () => this.ticked.set(ticked) })),
    );
  }

  saveOrder() {
    const songIds = this.detail()?.tracks.map((track) => track.id) ?? [];
    this.act((id) => this.api.reorder(id, songIds));
  }

  delete() {
    const playlist = this.detail();
    if (
      !playlist ||
      !window.confirm(`Delete the playlist "${playlist.name}"? This can't be undone.`)
    ) {
      return;
    }
    this.api.deletePlaylist(playlist.id).subscribe({
      next: () => (location.hash = '#/playlists'),
      error: (err) => this.error.set(errorMessage(err)),
    });
  }

  /**
   * Make a change, then show the playlist as Navidrome has it now. With an order that isn't
   * saved yet, show only what was *changed*: loading the songs again would undo it.
   */
  private act(change: (id: string) => Observable<unknown>, changed?: Partial<PlaylistSummary>) {
    const playlist = this.detail();
    if (!playlist) {
      return;
    }
    this.error.set('');
    change(playlist.id).subscribe({
      next: () => {
        if (this.playlistId() !== playlist.id) {
          return;
        }
        if (changed && this.reordered()) {
          this.detail.update((detail) => detail && { ...detail, ...changed });
        } else {
          this.load(playlist.id);
        }
      },
      error: (err) => this.error.set(errorMessage(err)),
    });
  }
}
