import { NgTemplateOutlet } from '@angular/common';
import {
  ChangeDetectionStrategy,
  ChangeDetectorRef,
  Component,
  DestroyRef,
  ElementRef,
  OnDestroy,
  OnInit,
  afterNextRender,
  inject,
  viewChildren,
} from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { FormsModule } from '@angular/forms';
import { FontAwesomeModule } from '@fortawesome/angular-fontawesome';
import {
  faCheckCircle,
  faCopy,
  faFileExport,
  faFileImport,
  faTimesCircle,
  faTrashAlt,
  faUpload,
} from '@fortawesome/free-solid-svg-icons';
import { NgbModal, NgbModule } from '@ng-bootstrap/ng-bootstrap';
import { Subscription, finalize, from, merge, mergeMap, tap } from 'rxjs';
import { Status } from '../interfaces';
import { BatchUrlFilter, BatchUrlsService } from '../services/batch-urls.service';
import { ADD_REQUEST_CONCURRENCY, DownloadsService } from '../services/downloads.service';
import { ToastService } from '../services/toast.service';
import { BatchImportComponent } from './batch-import.component';
import { CompletedSectionComponent } from './completed-section.component';
import { DownloadingSectionComponent } from './downloading-section.component';
import { PlaylistBrowserComponent } from './playlist-browser.component';

/** The Download tab: the URL box, the tools and the shared download lists. */
@Component({
  selector: 'app-download-tab',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [
    FormsModule,
    NgTemplateOutlet,
    FontAwesomeModule,
    NgbModule,
    DownloadingSectionComponent,
    CompletedSectionComponent,
  ],
  templateUrl: './download-tab.component.html',
  styleUrl: './download-tab.component.sass',
})
export class DownloadTabComponent implements OnInit, OnDestroy {
  readonly downloads = inject(DownloadsService);
  private toasts = inject(ToastService);
  private batchUrls = inject(BatchUrlsService);
  private cdr = inject(ChangeDetectorRef);
  private destroyRef = inject(DestroyRef);
  private modal = inject(NgbModal);

  addUrl = '';
  clipStart = '';
  clipEnd = '';
  addInProgress = false;
  cancelRequested = false;
  hasCookies = false;
  cookieUploadInProgress = false;
  // The narrow and wide layouts each have their own URL box; only one is displayed.
  readonly urlInputs = viewChildren<ElementRef<HTMLInputElement>>('urlInput');
  private addRequestSub?: Subscription;

  readonly faCheckCircle = faCheckCircle;
  readonly faCopy = faCopy;
  readonly faFileExport = faFileExport;
  readonly faFileImport = faFileImport;
  readonly faTimesCircle = faTimesCircle;
  readonly faTrashAlt = faTrashAlt;
  readonly faUpload = faUpload;

  constructor() {
    // The page opens ready for a pasted URL. This waits for the first render
    // to finish: moving focus inside change detection confuses its bookkeeping.
    afterNextRender(() => this.focusUrlInput());
    // The buttons wait for the queue to arrive.
    merge(this.downloads.queueChanged, this.downloads.doneChanged)
      .pipe(takeUntilDestroyed(this.destroyRef))
      .subscribe(() => this.cdr.markForCheck());
  }

  ngOnInit() {
    this.refreshCookieStatus();
  }

  ngOnDestroy() {
    this.addRequestSub?.unsubscribe();
  }

  addDownload() {
    this.addInProgress = true;
    this.cancelRequested = false;
    this.addRequestSub?.unsubscribe();
    const clip = { start: this.clipStart, end: this.clipEnd };
    this.addRequestSub = this.downloads.add(this.addUrl, clip).subscribe((status: Status) => {
      if (status.status === 'error' && !this.cancelRequested) {
        this.toasts.error(`Error adding URL: ${status.msg}`);
      } else if (status.status !== 'error') {
        // e.g. "Already in queue: ..." when the backend skipped a duplicate.
        if (status.msg) {
          this.toasts.info(status.msg);
        }
        // The times too: they belong to this song, and would cut the next one.
        this.addUrl = this.clipStart = this.clipEnd = '';
      }
      this.resetAddState();
    });
  }

  // Probe a playlist or channel URL and let the user pick which entries to
  // queue, each as a single download.
  browsePlaylist() {
    const url = this.addUrl.trim();
    if (!url) {
      return;
    }
    const ref = this.modal.open(PlaylistBrowserComponent, { size: 'lg', scrollable: true });
    ref.componentInstance.url = url;
    ref.result.then(
      (urls: string[]) => this.queueBrowsedEntries(urls),
      () => { /* dismissed */ },
    );
  }

  openBatchImportModal(): void {
    this.modal.open(BatchImportComponent);
  }

  private focusUrlInput() {
    for (const input of this.urlInputs()) {
      input.nativeElement.focus();
    }
  }

  cancelAdding() {
    this.cancelRequested = true;
    this.downloads.cancelAdd().subscribe({
      next: () => {
        this.addRequestSub?.unsubscribe();
        this.resetAddState();
      },
      error: (err) => {
        this.cancelRequested = false;
        console.error('Failed to cancel adding:', err?.message || err);
      }
    });
  }

  private resetAddState() {
    this.addRequestSub = undefined;
    this.addInProgress = false;
    this.cancelRequested = false;
    this.cdr.markForCheck();
  }

  private queueBrowsedEntries(urls: string[]) {
    if (!urls?.length) {
      return;
    }
    let queued = 0;
    let failed = 0;
    let firstError = '';
    from(urls).pipe(
      mergeMap(
        url => this.downloads.add(url).pipe(
          tap((status: Status) => {
            if (status.status === 'error') {
              failed++;
              firstError ||= status.msg || 'Unknown error';
            } else {
              queued++;
            }
          }),
        ),
        ADD_REQUEST_CONCURRENCY,
      ),
      takeUntilDestroyed(this.destroyRef),
      finalize(() => {
        if (failed > 0) {
          this.toasts.error(`Queued ${queued} of ${urls.length}; ${failed} failed: ${firstError}`);
        } else if (queued > 0) {
          this.toasts.info(`Queued ${queued} ${queued === 1 ? 'item' : 'items'}`);
        }
        this.cdr.markForCheck();
      }),
    ).subscribe();
  }

  exportBatchUrls(filter: BatchUrlFilter): void {
    this.batchUrls.export(filter);
  }

  copyBatchUrls(filter: BatchUrlFilter): void {
    this.batchUrls.copy(filter);
  }

  onCookieFileSelect(event: Event) {
    const input = event.target as HTMLInputElement;
    if (!input.files?.length) return;
    this.cookieUploadInProgress = true;
    this.cdr.markForCheck();
    this.downloads.uploadCookies(input.files[0]).subscribe({
      next: (response) => {
        if (response?.status === 'ok') {
          this.hasCookies = true;
        } else {
          this.refreshCookieStatus();
          this.toasts.error(`Error uploading cookies: ${this.formatErrorMessage(response?.msg)}`);
        }
        this.cookieUploadInProgress = false;
        input.value = '';
        this.cdr.markForCheck();
      },
      error: () => {
        this.refreshCookieStatus();
        this.cookieUploadInProgress = false;
        input.value = '';
        this.toasts.error('Error uploading cookies.');
        this.cdr.markForCheck();
      }
    });
  }

  private formatErrorMessage(error: unknown): string {
    if (typeof error === 'string') {
      return error;
    }
    if (error && typeof error === 'object') {
      const obj = error as Record<string, unknown>;
      for (const key of ['msg', 'reason', 'error', 'detail']) {
        const value = obj[key];
        if (typeof value === 'string' && value.trim()) {
          return value;
        }
      }
      try {
        return JSON.stringify(error);
      } catch {
        return 'Unknown error';
      }
    }
    return 'Unknown error';
  }

  deleteCookies() {
    this.downloads.deleteCookies().subscribe({
      next: (response) => {
        if (response?.status === 'ok') {
          this.refreshCookieStatus();
          return;
        }
        this.refreshCookieStatus();
        this.toasts.error(`Error deleting cookies: ${this.formatErrorMessage(response?.msg)}`);
      },
      error: () => {
        this.refreshCookieStatus();
        this.toasts.error('Error deleting cookies.');
      }
    });
  }

  private refreshCookieStatus() {
    this.downloads.getCookieStatus().subscribe(data => {
      this.hasCookies = !!(data && typeof data === 'object' && 'has_cookies' in data && data.has_cookies);
      this.cdr.markForCheck();
    });
  }
}
