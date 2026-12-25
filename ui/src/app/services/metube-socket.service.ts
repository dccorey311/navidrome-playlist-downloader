import { ApplicationRef, Injectable, inject } from '@angular/core';
import { Socket } from 'ngx-socket-io';

/** The live updates. Connected by the shell, once somebody is logged in. */
@Injectable({ providedIn: 'root' })
export class MeTubeSocket extends Socket {
  constructor() {
    const appRef = inject(ApplicationRef);

    const path = document.location.pathname.replace(/share-target/, '') + 'socket.io';
    super({ url: '', options: { path, autoConnect: false } }, appRef);
  }
}
