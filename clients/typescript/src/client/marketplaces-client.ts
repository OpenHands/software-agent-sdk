import { HttpClient, type FetchLike, type CallOptions } from './http-client';
import type { ApiKeyProvider, AuthScheme } from './credentials';
import type {
  AddMarketplaceRequest,
  CombinedMarketplaceCatalog,
  InstallMarketplaceEntryRequest,
  InstallMarketplaceEntryResponse,
  MarketplaceSource,
  UpdateMarketplaceRequest,
} from '../models/api';

export interface MarketplacesClientOptions {
  host: string;
  apiKey?: string;
  apiKeyProvider?: ApiKeyProvider;
  authScheme?: AuthScheme;
  /** Sends every HTTP request. Defaults to the global `fetch`. */
  fetch?: FetchLike;
  timeout?: number;
}

/** Marketplace sources and their combined catalog (`/api/marketplaces`). */
export class MarketplacesClient {
  public readonly host: string;
  public readonly apiKey?: string;
  private readonly client: HttpClient;

  constructor(options: MarketplacesClientOptions) {
    this.host = options.host.replace(/\/$/, '');
    this.apiKey = options.apiKey;
    this.client = new HttpClient({
      baseUrl: this.host,
      apiKey: this.apiKey,
      apiKeyProvider: options.apiKeyProvider,
      authScheme: options.authScheme,
      fetch: options.fetch,
      // Adding or refreshing a marketplace clones its repository.
      timeout: options.timeout || 120000,
    });
  }

  async listMarketplaces(callOptions?: CallOptions): Promise<MarketplaceSource[]> {
    const response = await this.client.get<MarketplaceSource[]>('/api/marketplaces', callOptions);
    return response.data;
  }

  async addMarketplace(
    request: AddMarketplaceRequest,
    callOptions?: CallOptions
  ): Promise<MarketplaceSource> {
    const response = await this.client.post<MarketplaceSource>(
      '/api/marketplaces',
      request,
      callOptions
    );
    return response.data;
  }

  async updateMarketplace(
    name: string,
    request: UpdateMarketplaceRequest,
    callOptions?: CallOptions
  ): Promise<MarketplaceSource> {
    const response = await this.client.patch<MarketplaceSource>(
      this.path(name),
      request,
      callOptions
    );
    return response.data;
  }

  async removeMarketplace(name: string, callOptions?: CallOptions): Promise<void> {
    await this.client.delete(this.path(name), callOptions);
  }

  async refreshMarketplace(name: string, callOptions?: CallOptions): Promise<MarketplaceSource> {
    const response = await this.client.post<MarketplaceSource>(
      `${this.path(name)}/refresh`,
      undefined,
      callOptions
    );
    return response.data;
  }

  /** Entries of every marketplace, or of one when `marketplace` is given. */
  async getCatalog(
    marketplace?: string,
    callOptions?: CallOptions
  ): Promise<CombinedMarketplaceCatalog> {
    const response = await this.client.get<CombinedMarketplaceCatalog>(
      '/api/marketplaces/catalog',
      { params: { marketplace }, ...callOptions }
    );
    return response.data;
  }

  async installEntry(
    marketplace: string,
    request: InstallMarketplaceEntryRequest,
    callOptions?: CallOptions
  ): Promise<InstallMarketplaceEntryResponse> {
    const response = await this.client.post<InstallMarketplaceEntryResponse>(
      `${this.path(marketplace)}/install`,
      request,
      callOptions
    );
    return response.data;
  }

  private path(name: string): string {
    return `/api/marketplaces/${encodeURIComponent(name)}`;
  }
}
