import { ChangeDetectionStrategy, Component, DestroyRef, effect, inject, signal } from '@angular/core';
import { takeUntilDestroyed } from '@angular/core/rxjs-interop';
import { SwUpdate } from '@angular/service-worker';
import { LoginComponent, ShellComponent, ToastContainerComponent } from './components';
import { SessionService } from './services/session.service';
import { ThemeService } from './services/theme.service';

/** The login page, or the app once somebody is logged in. */
@Component({
  selector: 'app-root',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [LoginComponent, ShellComponent, ToastContainerComponent],
  template: `
    @if (outdated()) {
      <div class="alert alert-info rounded-0 mb-0 d-flex flex-wrap align-items-center justify-content-center gap-3" role="status">
        <span>There's a new version of this app.</span>
        <button type="button" class="btn btn-sm btn-primary" (click)="reload()">Reload</button>
      </div>
    }
    @if (session.info()) {
      <app-shell />
    } @else if (session.ready()) {
      <app-login />
    }
    <app-toast-container />
  `,
})
export class App {
  readonly session = inject(SessionService);
  /** Set once an update is ready: this page keeps running the old version until it's reloaded. */
  readonly outdated = signal(false);

  constructor() {
    // Created here so the login page is themed too.
    inject(ThemeService);
    this.session.check().subscribe();
    const updates = inject(SwUpdate, { optional: true });
    if (updates?.isEnabled) {
      updates.versionUpdates.pipe(takeUntilDestroyed(inject(DestroyRef))).subscribe((event) => {
        if (event.type === 'VERSION_READY') this.outdated.set(true);
      });
      // Otherwise only a reload looks for one, and a page can stay open for days. A new version
      // restarts the server, which ends every login.
      effect(() => {
        if (this.session.info()) {
          updates.checkForUpdate().catch(() => false);
        }
      });
    }
  }

  reload() {
    location.reload();
  }
}
