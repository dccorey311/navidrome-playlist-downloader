import { Injectable, OnDestroy, inject, signal } from '@angular/core';
import { CookieService } from 'ngx-cookie-service';
import { Theme } from '../interfaces';
import { Themes } from '../theme';

/**
 * Light, dark or the system's choice. Kept in a cookie, which the server sets
 * to DEFAULT_THEME (dark) on a first visit. Not under MeTube's cookie name:
 * its default was 'auto', which would stick here as if it had been chosen.
 */
@Injectable({ providedIn: 'root' })
export class ThemeService implements OnDestroy {
  private cookies = inject(CookieService);
  private systemDark = window.matchMedia('(prefers-color-scheme: dark)');
  private readonly onSystemChange = () => this.apply();

  readonly themes = Themes;
  readonly active = signal<Theme>(
    Themes.find((theme) => theme.id === this.cookies.get('theme')) ??
      Themes.find((theme) => theme.id === 'dark')!,
  );

  constructor() {
    this.apply();
    this.systemDark.addEventListener('change', this.onSystemChange);
  }

  ngOnDestroy() {
    this.systemDark.removeEventListener('change', this.onSystemChange);
  }

  choose(theme: Theme) {
    this.cookies.set('theme', theme.id, { expires: 3650, sameSite: 'Lax' });
    this.active.set(theme);
    this.apply();
  }

  private apply() {
    const id = this.active().id;
    const shown = id === 'auto' ? (this.systemDark.matches ? 'dark' : 'light') : id;
    document.documentElement.setAttribute('data-bs-theme', shown);
  }
}
