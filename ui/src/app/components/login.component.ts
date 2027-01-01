import { ChangeDetectionStrategy, Component, inject, signal } from '@angular/core';
import { FormsModule } from '@angular/forms';
import { finalize } from 'rxjs';
import { errorMessage } from '../error-message';
import { SessionService } from '../services/session.service';

@Component({
  selector: 'app-login',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [FormsModule],
  template: `
    <main class="container py-5">
      <div class="panel login mx-auto">
        <div class="text-center mb-3">
          <img src="assets/icons/icon.svg" alt="" width="72" height="72" />
          <h1 class="h4 mt-3 mb-0">Playlist Downloader</h1>
        </div>
        <p class="text-body-secondary">
          Log in with your own Navidrome username and password. Playlists are created in your account.
        </p>
        @if (session.notice(); as notice) {
          <p class="alert alert-info" role="status">{{ notice }}</p>
        }
        <form (ngSubmit)="submit()">
          <label class="form-label w-100">
            Username
            <input
              class="form-control mt-1"
              name="username"
              autocomplete="username"
              autocapitalize="none"
              required
              maxlength="128"
              [(ngModel)]="username"
            />
          </label>
          <label class="form-label w-100">
            Password
            <input
              class="form-control mt-1"
              name="password"
              type="password"
              autocomplete="current-password"
              required
              maxlength="512"
              [(ngModel)]="password"
            />
          </label>
          <button type="submit" class="btn btn-primary w-100 mt-2" [disabled]="busy()">Log in</button>
          @if (error() || session.error(); as message) {
            <p class="text-danger mt-3 mb-0" role="alert">{{ message }}</p>
          }
        </form>
      </div>
    </main>
  `,
  styles: `
    .login {
      max-width: 26rem;
      padding: 1.75rem;
    }
  `,
})
export class LoginComponent {
  readonly session = inject(SessionService);

  username = '';
  password = '';
  readonly busy = signal(false);
  readonly error = signal('');

  submit() {
    if (this.busy() || !this.username.trim() || !this.password) {
      return;
    }
    this.busy.set(true);
    this.error.set('');
    this.session
      .login(this.username, this.password)
      .pipe(finalize(() => this.busy.set(false)))
      .subscribe({ error: (err) => this.error.set(errorMessage(err)) });
  }
}
