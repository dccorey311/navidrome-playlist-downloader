import { ApplicationRef, Injectable } from '@angular/core';
import { Socket } from 'ngx-socket-io';

/** The live updates. Connected by the shell, once somebody is logged in. */
@Injectable({ providedIn: 'root' })
export class MeTubeSocket extends Socket {
  constructor() {
    const path = document.location.pathname.replace(/share-target/, '') + 'socket.io';
    // The library asks for the whole page to be rendered after every single event, which froze
    // it while hundreds of downloads were cleared. Angular does that by itself, once for all
    // events that came in together.
    const appRef = { tick: () => undefined } as unknown as ApplicationRef;
    super({ url: '', options: { path, autoConnect: false } }, appRef);
  }
}
