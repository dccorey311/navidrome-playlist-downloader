import { HttpClient } from '@angular/common/http';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  DestroyRef,
  OnDestroy,
  computed,
  inject,
  linkedSignal,
  signal,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import { faGithub } from '@fortawesome/free-brands-svg-icons';
import {
  faCheck,
  faClock,
  faDownload,
  faTachometerAlt,
  faTimesCircle,
  faUser,
} from '@fortawesome/free-solid-svg-icons';
import { NgbDropdownModule } from '@ng-bootstrap/ng-bootstrap';
import { fromEvent, merge } from 'rxjs';
import { SpeedPipe } from '../pipes';
import { DownloadsService } from '../services/downloads.service';
import { ImportTurnService } from '../services/import-turn.service';
import { MeTubeSocket } from '../services/metube-socket.service';
import { SessionService } from '../services/session.service';
import { ThemeService } from '../services/theme.service';
import { ToastService } from '../services/toast.service';
import { DownloadTabComponent } from './download-tab.component';
import { ImportPage, ImportTabComponent } from './import-tab.component';
import { PlaylistsTabComponent } from './playlists-tab.component';

type Tab = 'download' | 'import' | 'playlists';

interface VersionInfo {
  'yt-dlp': string;
  version: string;
}

/** Everything behind the login: the navbar with its three tabs, and the live connection. */
@Component({
  selector: 'app-shell',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    FontAwesomeModule,
    NgbDropdownModule,
    SpeedPipe,
    DownloadTabComponent,
    ImportTabComponent,
    PlaylistsTabComponent,
  ],
  templateUrl: './shell.component.html',
  styleUrl: './shell.component.sass',
})
export class ShellComponent implements OnDestroy {
  readonly session = inject(SessionService);
  readonly theme = inject(ThemeService);
  readonly turn = inject(ImportTurnService);
  private downloads = inject(DownloadsService);
  private socket = inject(MeTubeSocket);
  private http = inject(HttpClient);
  private toasts = inject(ToastService);
  private cdr = inject(ChangeDetectorRef);
  private destroyRef = inject(DestroyRef);

  readonly tabs: { id: Tab; label: string }[] = [
    { id: 'download', label: 'Download' },
    { id: 'import', label: 'Import playlist' },
    { id: 'playlists', label: 'My playlists' },
  ];
  // The address decides: #/download, #/import (then #/review and #/done),
  // #/playlists or #/playlists/<id>.
  private readonly route = signal(location.hash);
  private readonly name = computed(() => this.route().split('/')[1] ?? '');
  readonly tab = computed<Tab>(() => {
    if (['import', 'review', 'done'].includes(this.name())) return 'import';
    return this.name() === 'playlists' ? 'playlists' : 'download';
  });
  // Where the import was left, so that its tab leads back there.
  readonly importPage = linkedSignal<string, ImportPage>({
    source: this.name,
    computation: (name, previous) =>
      ['import', 'review', 'done'].includes(name)
        ? (name as ImportPage)
        : (previous?.value ?? 'import'),
  });
  readonly playlistId = computed(() => {
    const id = this.tab() === 'playlists' ? this.route().split('/')[2] : '';
    return id ? decodeURIComponent(id) : null;
  });
  link(tab: Tab): string {
    return `#/${tab === 'import' ? this.importPage() : tab}`;
  }

  readonly version = signal<VersionInfo | null>(null);

  active = 0;
  queued = 0;
  completed = 0;
  failed = 0;
  speed = 0;

  readonly faCheck = faCheck;
  readonly faClock = faClock;
  readonly faDownload = faDownload;
  readonly faGithub = faGithub;
  readonly faTachometerAlt = faTachometerAlt;
  readonly faTimesCircle = faTimesCircle;
  readonly faUser = faUser;

  constructor() {
    fromEvent(window, 'hashchange')
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => {
        this.route.set(location.hash);
        window.scrollTo(0, 0);
      });
    merge(this.downloads.queueChanged, this.downloads.doneChanged, this.downloads.updated)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.updateMetrics());
    this.updateMetrics();
    this.downloads.ytdlOptionsChanged.pipe(takeUntilDestroyed(this.destroyRef)).subscribe((data) => {
      if (!data['success']) {
        this.toasts.error('Error reloading yt-dlp options: ' + data['msg']);
      }
    });

    this.socket
      .fromEvent('connect')
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.fetchVersion());
    // The server turns away, or hangs up on, a page whose session has ended.
    this.socket
      .fromEvent('connect_error')
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.session.check().subscribe());
    this.socket
      .fromEvent<string>('disconnect')
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe((reason) => {
        if (reason === 'io server disconnect') {
          // Still logged in when another tab has logged in anew. The client
          // reconnects by itself in every other case.
          this.session.check().subscribe((ok) => {
            if (ok && !this.destroyRef.destroyed) {
              this.socket.connect();
            }
          });
        }
      });
    this.turn.watch().pipe(takeUntilDestroyed(this.destroyRef)).subscribe();
    this.downloads.loading = true;
    this.socket.connect();
  }

  ngOnDestroy() {
    this.socket.disconnect();
  }

  private fetchVersion() {
    this.http.get<VersionInfo>('version').subscribe({
      next: (version) => this.version.set(version),
      error: () => this.version.set(null),
    });
  }

  private updateMetrics() {
    this.active = this.queued = this.completed = this.failed = this.speed = 0;
    this.downloads.queue.forEach((download) => {
      if (['downloading', 'preparing', 'postprocessing'].includes(download.status)) {
        this.active++;
        this.speed += (download.status === 'downloading' && download.speed) || 0;
      } else if (['queued', 'pending', 'scheduled'].includes(download.status)) {
        this.queued++;
      }
    });
    this.downloads.done.forEach((download) => {
      if (download.status === 'finished') {
        this.completed++;
      } else if (download.status === 'error') {
        this.failed++;
      }
    });
    this.cdr.markForCheck();
  }
}
