import { createRuntimeHttpClients } from './runtime-transport';
import type { RuntimeServiceClientOptions } from './runtime-transport';
import type { HttpClient, CallOptions } from './http-client';
import type {
  FileHomeOptions,
  FileHomeResponse,
  FileSearchSubdirsOptions,
  FileSubdirectoryPage,
} from '../models/api';
import type { AgentServerArchiveQuery } from '../models/agent-server-api';
import type { Success } from '../types/base';

export type FileArchiveFormat = NonNullable<AgentServerArchiveQuery['format']>;

export interface FileArchiveOptions {
  format?: FileArchiveFormat;
  baseRef?: string | null;
  useDefaultExcludes?: boolean;
  exclude?: string[];
}

export type FileClientOptions = RuntimeServiceClientOptions;

export type FileUploadContent = string | Blob | File;

export class FileClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly runtimeClient: HttpClient;
  private readonly serverClient: HttpClient;

  constructor(options: FileClientOptions) {
    const { serverClient, runtimeClient } = createRuntimeHttpClients(options);
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.runtimeClient = runtimeClient;
    this.serverClient = serverClient;
  }

  async searchSubdirectories(
    path: string,
    options: FileSearchSubdirsOptions = {},
    callOptions?: CallOptions
  ): Promise<FileSubdirectoryPage> {
    const response = await this.serverClient.get<FileSubdirectoryPage>('/api/file/search_subdirs', {
      params: {
        path,
        page_id: options.pageId,
        limit: options.limit,
        include_hidden: options.includeHidden || undefined,
      },
      ...callOptions,
    });
    return response.data;
  }

  async getHome(
    options: FileHomeOptions = {},
    callOptions?: CallOptions
  ): Promise<FileHomeResponse> {
    const response = await this.serverClient.get<FileHomeResponse>('/api/file/home', {
      params: {
        include_hidden: options.includeHidden || undefined,
      },
      ...callOptions,
    });
    return response.data;
  }

  async downloadFile(path: string, callOptions?: CallOptions): Promise<ArrayBuffer> {
    const response = await this.runtimeClient.get<ArrayBuffer>('/api/file/download', {
      params: { path },
      responseType: 'arrayBuffer',
      cache: 'no-store',
      ...callOptions,
    });
    return response.data;
  }

  async downloadTextFile(path: string, callOptions?: CallOptions): Promise<string> {
    return new TextDecoder().decode(await this.downloadFile(path, callOptions));
  }

  async uploadFile(
    content: FileUploadContent,
    destinationPath: string,
    fileName?: string,
    callOptions?: CallOptions
  ): Promise<Success> {
    const formData = new FormData();
    const fileConstructor = typeof File === 'undefined' ? undefined : File;

    if (fileConstructor && content instanceof fileConstructor) {
      formData.append('file', content, fileName || content.name);
    } else if (content instanceof Blob) {
      formData.append('file', content, fileName || 'blob-file');
    } else {
      formData.append(
        'file',
        new Blob([content], { type: 'text/plain' }),
        fileName || 'text-file.txt'
      );
    }

    const response = await this.runtimeClient.post<Success>('/api/file/upload', formData, {
      params: { path: destinationPath },
      ...callOptions,
    });
    return response.data;
  }

  async uploadTextFile(
    text: string,
    destinationPath: string,
    fileName?: string,
    callOptions?: CallOptions
  ): Promise<Success> {
    return this.uploadFile(text, destinationPath, fileName, callOptions);
  }

  /** Download a zip/tar archive of a directory as a browser-compatible Blob. */
  async downloadArchive(
    path: string,
    options: FileArchiveOptions = {},
    callOptions?: CallOptions
  ): Promise<Blob> {
    const response = await this.runtimeClient.get<Blob>('/api/file/archive', {
      params: {
        path,
        format: options.format,
        base_ref: options.baseRef ?? undefined,
        use_default_excludes: options.useDefaultExcludes,
        exclude: options.exclude,
      },
      responseType: 'blob',
      cache: 'no-store',
      ...callOptions,
    });
    return response.data;
  }

  /** Same archive as {@link downloadArchive}, as an ArrayBuffer. */
  async downloadArchiveBuffer(
    path: string,
    options: FileArchiveOptions = {},
    callOptions?: CallOptions
  ): Promise<ArrayBuffer> {
    const response = await this.runtimeClient.get<ArrayBuffer>('/api/file/archive', {
      params: {
        path,
        format: options.format,
        base_ref: options.baseRef ?? undefined,
        use_default_excludes: options.useDefaultExcludes,
        exclude: options.exclude,
      },
      responseType: 'arrayBuffer',
      cache: 'no-store',
      ...callOptions,
    });
    return response.data;
  }

  async downloadTrajectory(conversationId: string, callOptions?: CallOptions): Promise<Blob> {
    const response = await this.runtimeClient.get<Blob>(
      `/api/file/download-trajectory/${encodeURIComponent(conversationId)}`,
      { responseType: 'blob', ...callOptions }
    );
    return response.data;
  }

  close(): void {
    this.runtimeClient.close();
  }
}
