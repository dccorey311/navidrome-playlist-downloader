import { ChangeDetectionStrategy, Component, inject } from '@angular/core';
import { LoginComponent, ShellComponent, ToastContainerComponent } from './components';
import { SessionService } from './services/session.service';
import { ThemeService } from './services/theme.service';

/** The login page, or the app once somebody is logged in. */
@Component({
  selector: 'app-root',
  changeDetection: ChangeDetectionStrategy.OnPush,
  imports: [LoginComponent, ShellComponent, ToastContainerComponent],
  template: `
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

  constructor() {
    // Created here so the login page is themed too.
    inject(ThemeService);
    this.session.check().subscribe();
  }
}
