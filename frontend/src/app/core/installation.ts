import { Injectable, inject, signal } from '@angular/core';
import { Title } from '@angular/platform-browser';

import { Api } from './api';

export interface InstallationInfo {
  name: string;
  language: string;
  setup_open: boolean;
  test_installation?: boolean;
  held?: boolean;
  copy?: CopyInfo | null;
}

/** A test copy: the installation it was copied from, the backup's time, its end date. */
export interface CopyInfo {
  of: string;
  from: string | null;
  until: string | null;
}

/** The installation itself: its name (shown everywhere), its language, whether it's set up. */
@Injectable({ providedIn: 'root' })
export class Installation {
  private readonly api = inject(Api);
  private readonly title = inject(Title);
  readonly name = signal('P42cloud');
  readonly language = signal('en');
  readonly setupOpen = signal(false);
  /** Not production: a banner says so, and whether messages and outside calls are held. */
  readonly testInstallation = signal(false);
  readonly held = signal(false);
  readonly copy = signal<CopyInfo | null>(null);

  async load(): Promise<void> {
    try {
      const { data } = await this.api.get<InstallationInfo>('/api/v1/installation', {
        quiet: true,
      });
      this.name.set(data.name);
      this.language.set(data.language);
      this.setupOpen.set(data.setup_open);
      this.testInstallation.set(data.test_installation ?? false);
      this.held.set(data.held ?? false);
      this.copy.set(data.copy ?? null);
      this.title.setTitle(data.name);
    } catch {
      // The built-in name stays.
    }
  }
}
