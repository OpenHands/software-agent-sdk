import { HttpClient } from './http-client';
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
      // Adding or refreshing a marketplace clones its repository.
      timeout: options.timeout || 120000,
    });
  }

  async listMarketplaces(): Promise<MarketplaceSource[]> {
    const response = await this.client.get<MarketplaceSource[]>('/api/marketplaces');
    return response.data;
  }

  async addMarketplace(request: AddMarketplaceRequest): Promise<MarketplaceSource> {
    const response = await this.client.post<MarketplaceSource>('/api/marketplaces', request);
    return response.data;
  }

  async updateMarketplace(
    name: string,
    request: UpdateMarketplaceRequest
  ): Promise<MarketplaceSource> {
    const response = await this.client.patch<MarketplaceSource>(this.path(name), request);
    return response.data;
  }

  async removeMarketplace(name: string): Promise<void> {
    await this.client.delete(this.path(name));
  }

  async refreshMarketplace(name: string): Promise<MarketplaceSource> {
    const response = await this.client.post<MarketplaceSource>(`${this.path(name)}/refresh`);
    return response.data;
  }

  /** Entries of every marketplace, or of one when `marketplace` is given. */
  async getCatalog(marketplace?: string): Promise<CombinedMarketplaceCatalog> {
    const response = await this.client.get<CombinedMarketplaceCatalog>(
      '/api/marketplaces/catalog',
      { params: { marketplace } }
    );
    return response.data;
  }

  async installEntry(
    marketplace: string,
    request: InstallMarketplaceEntryRequest
  ): Promise<InstallMarketplaceEntryResponse> {
    const response = await this.client.post<InstallMarketplaceEntryResponse>(
      `${this.path(marketplace)}/install`,
      request
    );
    return response.data;
  }

  private path(name: string): string {
    return `/api/marketplaces/${encodeURIComponent(name)}`;
  }
}
