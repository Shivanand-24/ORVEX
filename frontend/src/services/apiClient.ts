/**
 * ORVEX Base API Client
 *
 * Provides central fetch configuration and utility methods for communicating with
 * the ORVEX FastAPI backend service foundation.
 */

const API_BASE_URL =
  import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000/api/v1';

export interface HealthCheckResponse {
  status: string;
  service: string;
  version: string;
}

export interface ApiOrganization {
  id: string;
  name: string;
  slug: string;
  created_at: string;
  updated_at: string;
}

export interface ApiUser {
  id: string;
  email: string;
  full_name: string;
  created_at: string;
  updated_at: string;
}

export interface ApiMembership {
  id: string;
  organization_id: string;
  user_id: string;
  role: 'admin' | 'member' | 'analyst';
  created_at: string;
  updated_at: string;
  user?: ApiUser;
}

export interface ApiKnowledgeSource {
  id: string;
  organization_id: string;
  name: string;
  description?: string | null;
  created_at: string;
  updated_at: string;
  document_count?: number;
}

export interface ApiKnowledgeDocument {
  id: string;
  organization_id: string;
  source_id: string;
  name: string;
  file_type: string;
  storage_path: string;
  size_bytes: number;
  processing_status: string;
  indexing_status: string;
  status: 'Pending' | 'Processing' | 'Processed' | 'Failed';
  readiness: 'NotIndexed' | 'Indexing' | 'Indexed' | 'IndexFailed';
  summary?: string | null;
  content_hash?: string | null;
  error_message?: string | null;
  chunk_count?: number;
  created_at: string;
  updated_at: string;
}

export interface ApiConversation {
  id: string;
  organization_id: string;
  user_id: string;
  title: string;
  created_at: string;
  updated_at: string;
  message_count?: number;
}

export interface ApiCitation {
  chunk_id: string;
  document_id: string;
  document_name: string;
  source_id: string;
  source_name: string;
  score: number;
  snippet: string;
}

export interface ApiAssistantMessage {
  id: string;
  conversation_id: string;
  role: 'user' | 'assistant' | 'system';
  content: string;
  tokens_used: number;
  latency_ms: number;
  citations?: ApiCitation[];
  created_at: string;
}

export interface ApiChatPromptRequest {
  content: string;
  system_instruction?: string | null;
  model?: string | null;
  temperature?: number | null;
  max_tokens?: number | null;
}

export interface ApiChatResponse {
  conversation_id: string;
  user_message: ApiAssistantMessage;
  assistant_message: ApiAssistantMessage;
  provider: string;
  model: string;
  finish_reason?: string | null;
}

export interface ApiAgent {
  id: string;
  organization_id: string;
  created_by_user_id: string;
  name: string;
  description: string;
  domain: string;
  status: 'Active' | 'Paused' | string;
  system_instructions: string;
  require_approval: boolean;
  tools: string[];
  knowledge_source_ids: string[];
  owner?: string | null;
  created_at: string;
  updated_at: string;
  executions?: number;
  success_rate?: string;
  last_run?: string;
}

export interface ApiAgentExecution {
  id: string;
  organization_id: string;
  agent_id: string;
  triggered_by_user_id?: string | null;
  source: string;
  source_reference_id?: string | null;
  input_prompt: string;
  status: 'pending' | 'running' | 'waiting_for_approval' | 'completed' | 'failed' | 'cancelled' | string;
  require_approval: boolean;
  approved_by_user_id?: string | null;
  output_result?: string | null;
  error_message?: string | null;
  tokens_used: number;
  latency_ms: number;
  started_at: string;
  completed_at?: string | null;
  created_at: string;
  updated_at: string;
}

export interface ApiAgentExecutionCreate {
  organization_id: string;
  triggered_by_user_id?: string | null;
  source?: string;
  source_reference_id?: string | null;
  input_prompt: string;
}

export interface ApiApprovalRequest {
  user_id: string;
}

export interface ApiCancellationRequest {
  user_id?: string | null;
  reason?: string | null;
}

export interface ApiWorkflowStep {
  id: string;
  workflow_id: string;
  step_order: number;
  type: string;
  title: string;
  description?: string | null;
  config: Record<string, unknown>;
  next_step_ids: string[];
  created_at: string;
  updated_at: string;
}

export interface ApiWorkflowStepCreate {
  id?: string;
  step_order: number;
  type: string;
  title: string;
  description?: string | null;
  config?: Record<string, unknown>;
  next_step_ids?: string[];
}

export interface ApiWorkflow {
  id: string;
  organization_id: string;
  created_by_user_id: string;
  name: string;
  description: string;
  status: 'Active' | 'Draft' | 'Paused' | string;
  trigger: string;
  trigger_type: string;
  created_at: string;
  updated_at: string;
  steps: ApiWorkflowStep[];
  executions: number;
  success_rate: string;
  last_run: string;
}

export interface ApiWorkflowCreate {
  organization_id: string;
  created_by_user_id?: string | null;
  name: string;
  description: string;
  status?: string;
  trigger_type?: string;
  trigger?: string;
  steps?: ApiWorkflowStepCreate[];
}

export interface ApiWorkflowUpdate {
  name?: string;
  description?: string;
  status?: string;
  trigger_type?: string;
  trigger?: string;
}

export interface ApiWorkflowExecution {
  id: string;
  workflow_id: string;
  triggered_by_user_id?: string | null;
  status: 'running' | 'waiting_approval' | 'completed' | 'failed' | 'cancelled' | string;
  started_at: string;
  completed_at?: string | null;
  execution_log: Array<Record<string, unknown>>;
}


export interface ApiRegisterRequest {
  email: string;
  full_name: string;
  password: string;
}

export interface ApiLoginRequest {
  email: string;
  password: string;
}

export interface ApiTokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
}

export const ACCESS_TOKEN_STORAGE_KEY = 'orvex_access_token';

const PUBLIC_AUTH_ENDPOINTS = new Set(['/auth/login', '/auth/register']);

type UnauthorizedHandler = () => void;
let unauthorizedHandler: UnauthorizedHandler | null = null;

export class ApiError extends Error {
  status: number;

  constructor(status: number, message: string) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
  }
}

export function getAccessToken(): string | null {
  try {
    return window.localStorage.getItem(ACCESS_TOKEN_STORAGE_KEY);
  } catch {
    return null;
  }
}

export function setAccessToken(token: string): void {
  try {
    window.localStorage.setItem(ACCESS_TOKEN_STORAGE_KEY, token);
  } catch {
    // ignore storage errors (e.g. private browsing restrictions)
  }
}

export function clearAccessToken(): void {
  try {
    window.localStorage.removeItem(ACCESS_TOKEN_STORAGE_KEY);
  } catch {
    // ignore storage errors
  }
}

export function setUnauthorizedHandler(handler: UnauthorizedHandler | null): void {
  unauthorizedHandler = handler;
}

function buildAuthHeaders(extraHeaders?: HeadersInit, includeJsonContentType = true): Record<string, string> {
  const headers: Record<string, string> = {};
  if (includeJsonContentType) {
    headers['Content-Type'] = 'application/json';
  }
  if (extraHeaders) {
    if (extraHeaders instanceof Headers) {
      extraHeaders.forEach((value, key) => {
        headers[key] = value;
      });
    } else if (Array.isArray(extraHeaders)) {
      for (const [key, value] of extraHeaders) {
        headers[key] = value;
      }
    } else {
      Object.assign(headers, extraHeaders);
    }
  }
  const token = getAccessToken();
  if (token && !headers.Authorization) {
    headers.Authorization = `Bearer ${token}`;
  }
  return headers;
}

async function parseErrorMessage(response: Response): Promise<string> {
  const fallback =
    response.status >= 500
      ? 'An unexpected server error occurred. Please try again.'
      : `Request failed (${response.status}).`;

  try {
    const errBody = await response.json();
    if (typeof errBody?.detail === 'string' && errBody.detail.trim()) {
      return errBody.detail.trim();
    }
    if (Array.isArray(errBody?.detail) && errBody.detail.length > 0) {
      const firstMsg = errBody.detail[0]?.msg;
      if (typeof firstMsg === 'string' && firstMsg.trim()) {
        return firstMsg.trim();
      }
    }
    if (typeof errBody?.message === 'string' && errBody.message.trim()) {
      return errBody.message.trim();
    }
  } catch {
    // ignore non-JSON error body
  }
  return fallback;
}

async function handleResponseError(endpoint: string, response: Response): Promise<never> {
  const message = await parseErrorMessage(response);
  const pathOnly = endpoint.split('?')[0];
  if (response.status === 401 && !PUBLIC_AUTH_ENDPOINTS.has(pathOnly)) {
    unauthorizedHandler?.();
  }
  throw new ApiError(response.status, message);
}

export const apiClient = {


  baseUrl: API_BASE_URL,

  async get<T>(endpoint: string, options?: RequestInit): Promise<T> {
    const { headers, ...rest } = options ?? {};
    const response = await fetch(`${API_BASE_URL}${endpoint}`, {
      method: 'GET',
      headers: buildAuthHeaders(headers, true),
      ...rest,
    });

    if (!response.ok) {
      return handleResponseError(endpoint, response);
    }

    return response.json();
  },

  async post<T>(endpoint: string, body: unknown, options?: RequestInit): Promise<T> {
    const { headers, ...rest } = options ?? {};
    const response = await fetch(`${API_BASE_URL}${endpoint}`, {
      method: 'POST',
      headers: buildAuthHeaders(headers, true),
      body: JSON.stringify(body),
      ...rest,
    });

    if (!response.ok) {
      return handleResponseError(endpoint, response);
    }

    return response.json();
  },

  async postFormData<T>(endpoint: string, formData: FormData, options?: RequestInit): Promise<T> {
    const { headers, ...rest } = options ?? {};
    const response = await fetch(`${API_BASE_URL}${endpoint}`, {
      method: 'POST',
      headers: buildAuthHeaders(headers, false),
      body: formData,
      ...rest,
    });

    if (!response.ok) {
      return handleResponseError(endpoint, response);
    }

    return response.json();
  },

  async patch<T>(endpoint: string, body: unknown, options?: RequestInit): Promise<T> {
    const { headers, ...rest } = options ?? {};
    const response = await fetch(`${API_BASE_URL}${endpoint}`, {
      method: 'PATCH',
      headers: buildAuthHeaders(headers, true),
      body: JSON.stringify(body),
      ...rest,
    });

    if (!response.ok) {
      return handleResponseError(endpoint, response);
    }

    return response.json();
  },

  async put<T>(endpoint: string, body: unknown, options?: RequestInit): Promise<T> {
    const { headers, ...rest } = options ?? {};
    const response = await fetch(`${API_BASE_URL}${endpoint}`, {
      method: 'PUT',
      headers: buildAuthHeaders(headers, true),
      body: JSON.stringify(body),
      ...rest,
    });

    if (!response.ok) {
      return handleResponseError(endpoint, response);
    }

    return response.json();
  },


  async delete(endpoint: string, options?: RequestInit): Promise<void> {
    const { headers, ...rest } = options ?? {};
    const response = await fetch(`${API_BASE_URL}${endpoint}`, {
      method: 'DELETE',
      headers: buildAuthHeaders(headers, true),
      ...rest,
    });

    if (!response.ok) {
      return handleResponseError(endpoint, response);
    }
  },

  // Authentication API
  auth: {
    register: (data: ApiRegisterRequest) =>
      apiClient.post<ApiUser>('/auth/register', data),
    login: (data: ApiLoginRequest) =>
      apiClient.post<ApiTokenResponse>('/auth/login', data),
    me: () => apiClient.get<ApiUser>('/auth/me'),
  },

  async checkHealth(): Promise<HealthCheckResponse> {
    return this.get<HealthCheckResponse>('/health');
  },

  // Organizations API
  organizations: {
    list: () => apiClient.get<ApiOrganization[]>('/organizations'),
    get: (id: string) => apiClient.get<ApiOrganization>(`/organizations/${id}`),
    create: (data: { name: string; slug?: string }) =>
      apiClient.post<ApiOrganization>('/organizations', data),
    update: (id: string, data: { name?: string; slug?: string }) =>
      apiClient.patch<ApiOrganization>(`/organizations/${id}`, data),
  },

  // Users API
  users: {
    list: () => apiClient.get<ApiUser[]>('/users'),
    get: (id: string) => apiClient.get<ApiUser>(`/users/${id}`),
    create: (data: { email: string; full_name: string }) =>
      apiClient.post<ApiUser>('/users', data),
  },

  // Memberships API
  memberships: {
    list: (orgId: string) =>
      apiClient.get<ApiMembership[]>(`/organizations/${orgId}/members`),
    add: (orgId: string, data: { user_id: string; role?: 'admin' | 'member' | 'analyst' }) =>
      apiClient.post<ApiMembership>(`/organizations/${orgId}/members`, data),
    updateRole: (orgId: string, membershipId: string, role: 'admin' | 'member' | 'analyst') =>
      apiClient.patch<ApiMembership>(`/organizations/${orgId}/members/${membershipId}`, { role }),
    remove: (orgId: string, membershipId: string) =>
      apiClient.delete(`/organizations/${orgId}/members/${membershipId}`),
  },

  // Knowledge API
  knowledge: {
    sources: {
      list: (params?: { organization_id?: string; skip?: number; limit?: number }) => {
        const query = new URLSearchParams();
        if (params?.organization_id) query.append('organization_id', params.organization_id);
        if (params?.skip !== undefined) query.append('skip', String(params.skip));
        if (params?.limit !== undefined) query.append('limit', String(params.limit));
        const qs = query.toString();
        return apiClient.get<ApiKnowledgeSource[]>(qs ? `/knowledge/sources?${qs}` : '/knowledge/sources');
      },
      get: (sourceId: string, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.get<ApiKnowledgeSource>(`/knowledge/sources/${sourceId}${qs}`);
      },
      create: (data: { organization_id: string; name: string; description?: string }) =>
        apiClient.post<ApiKnowledgeSource>('/knowledge/sources', data),
      update: (sourceId: string, data: { name?: string; description?: string }, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.patch<ApiKnowledgeSource>(`/knowledge/sources/${sourceId}${qs}`, data);
      },
      delete: (sourceId: string, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.delete(`/knowledge/sources/${sourceId}${qs}`);
      },
    },
    documents: {
      list: (sourceId: string, params?: { organization_id?: string; skip?: number; limit?: number }) => {
        const query = new URLSearchParams();
        if (params?.organization_id) query.append('organization_id', params.organization_id);
        if (params?.skip !== undefined) query.append('skip', String(params.skip));
        if (params?.limit !== undefined) query.append('limit', String(params.limit));
        const qs = query.toString();
        return apiClient.get<ApiKnowledgeDocument[]>(qs ? `/knowledge/sources/${sourceId}/documents?${qs}` : `/knowledge/sources/${sourceId}/documents`);
      },
      get: (documentId: string, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.get<ApiKnowledgeDocument>(`/knowledge/documents/${documentId}${qs}`);
      },
      create: (sourceId: string, data: {
        name: string;
        file_type?: string;
        storage_path?: string;
        size_bytes?: number;
        summary?: string;
        organization_id?: string;
        status?: string;
        readiness?: string;
      }, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.post<ApiKnowledgeDocument>(`/knowledge/sources/${sourceId}/documents${qs}`, data);
      },
      update: (documentId: string, data: {
        name?: string;
        file_type?: string;
        storage_path?: string;
        size_bytes?: number;
        summary?: string;
        processing_status?: string;
        indexing_status?: string;
        status?: string;
        readiness?: string;
      }, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.patch<ApiKnowledgeDocument>(`/knowledge/documents/${documentId}${qs}`, data);
      },
      delete: (documentId: string, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.delete(`/knowledge/documents/${documentId}${qs}`);
      },
      upload: (sourceId: string, organizationId: string, file: File, title?: string) => {
        const formData = new FormData();
        formData.append('file', file);
        if (title && title.trim()) {
          formData.append('title', title.trim());
        }
        return apiClient.postFormData<ApiKnowledgeDocument>(
          `/knowledge/sources/${sourceId}/documents/upload?organization_id=${encodeURIComponent(organizationId)}`,
          formData
        );
      },
      reindex: (documentId: string, organizationId: string) =>
        apiClient.post<ApiKnowledgeDocument>(
          `/knowledge/documents/${documentId}/reindex?organization_id=${encodeURIComponent(organizationId)}`,
          {}
        ),
    },
  },

  // Knowledge top-level convenience methods
  createKnowledgeSource: (data: { organization_id: string; name: string; description?: string }) =>
    apiClient.knowledge.sources.create(data),
  getKnowledgeSources: (params?: { organization_id?: string; skip?: number; limit?: number }) =>
    apiClient.knowledge.sources.list(params),
  getKnowledgeSource: (sourceId: string, params?: { organization_id?: string }) =>
    apiClient.knowledge.sources.get(sourceId, params),
  updateKnowledgeSource: (sourceId: string, data: { name?: string; description?: string }, params?: { organization_id?: string }) =>
    apiClient.knowledge.sources.update(sourceId, data, params),
  deleteKnowledgeSource: (sourceId: string, params?: { organization_id?: string }) =>
    apiClient.knowledge.sources.delete(sourceId, params),
  createKnowledgeDocument: (sourceId: string, data: {
    name: string;
    file_type?: string;
    storage_path?: string;
    size_bytes?: number;
    summary?: string;
    organization_id?: string;
    status?: string;
    readiness?: string;
  }, params?: { organization_id?: string }) =>
    apiClient.knowledge.documents.create(sourceId, data, params),
  getKnowledgeDocuments: (sourceId: string, params?: { organization_id?: string; skip?: number; limit?: number }) =>
    apiClient.knowledge.documents.list(sourceId, params),
  getKnowledgeDocument: (documentId: string, params?: { organization_id?: string }) =>
    apiClient.knowledge.documents.get(documentId, params),
  updateKnowledgeDocument: (documentId: string, data: {
    name?: string;
    file_type?: string;
    storage_path?: string;
    size_bytes?: number;
    summary?: string;
    processing_status?: string;
    indexing_status?: string;
    status?: string;
    readiness?: string;
  }, params?: { organization_id?: string }) =>
    apiClient.knowledge.documents.update(documentId, data, params),
  deleteKnowledgeDocument: (documentId: string, params?: { organization_id?: string }) =>
    apiClient.knowledge.documents.delete(documentId, params),

  // Assistant API
  assistant: {
    conversations: {
      list: (params?: { organization_id?: string; skip?: number; limit?: number }) => {
        const query = new URLSearchParams();
        if (params?.organization_id) query.append('organization_id', params.organization_id);
        if (params?.skip !== undefined) query.append('skip', String(params.skip));
        if (params?.limit !== undefined) query.append('limit', String(params.limit));
        const qs = query.toString();
        return apiClient.get<ApiConversation[]>(qs ? `/assistant/conversations?${qs}` : '/assistant/conversations');
      },
      get: (id: string, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.get<ApiConversation>(`/assistant/conversations/${id}${qs}`);
      },
      create: (data: { organization_id: string; user_id?: string; title?: string }) =>
        apiClient.post<ApiConversation>('/assistant/conversations', data),
      update: (id: string, data: { title?: string }, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.patch<ApiConversation>(`/assistant/conversations/${id}${qs}`, data);
      },
      delete: (id: string, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.delete(`/assistant/conversations/${id}${qs}`);
      },
    },
    messages: {
      list: (conversationId: string, params?: { organization_id?: string; skip?: number; limit?: number }) => {
        const query = new URLSearchParams();
        if (params?.organization_id) query.append('organization_id', params.organization_id);
        if (params?.skip !== undefined) query.append('skip', String(params.skip));
        if (params?.limit !== undefined) query.append('limit', String(params.limit));
        const qs = query.toString();
        return apiClient.get<ApiAssistantMessage[]>(qs ? `/assistant/conversations/${conversationId}/messages?${qs}` : `/assistant/conversations/${conversationId}/messages`);
      },
      get: (messageId: string, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.get<ApiAssistantMessage>(`/assistant/messages/${messageId}${qs}`);
      },
      create: (conversationId: string, data: {
        role: 'user' | 'assistant' | 'system';
        content: string;
        tokens_used?: number;
        latency_ms?: number;
      }, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.post<ApiAssistantMessage>(`/assistant/conversations/${conversationId}/messages${qs}`, data);
      },
      chat: (conversationId: string, data: ApiChatPromptRequest, params?: { organization_id?: string }) => {
        const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
        return apiClient.post<ApiChatResponse>(`/assistant/conversations/${conversationId}/chat${qs}`, data);
      },
    },
  },

  // Assistant top-level convenience methods
  createConversation: (data: { organization_id: string; user_id?: string; title?: string }) =>
    apiClient.assistant.conversations.create(data),
  getConversations: (params?: { organization_id?: string; skip?: number; limit?: number }) =>
    apiClient.assistant.conversations.list(params),
  getConversation: (id: string, params?: { organization_id?: string }) =>
    apiClient.assistant.conversations.get(id, params),
  updateConversation: (id: string, data: { title?: string }, params?: { organization_id?: string }) =>
    apiClient.assistant.conversations.update(id, data, params),
  deleteConversation: (id: string, params?: { organization_id?: string }) =>
    apiClient.assistant.conversations.delete(id, params),
  createMessage: (conversationId: string, data: {
    role: 'user' | 'assistant' | 'system';
    content: string;
    tokens_used?: number;
    latency_ms?: number;
  }, params?: { organization_id?: string }) =>
    apiClient.assistant.messages.create(conversationId, data, params),
  getConversationMessages: (conversationId: string, params?: { organization_id?: string; skip?: number; limit?: number }) =>
    apiClient.assistant.messages.list(conversationId, params),
  getMessage: (messageId: string, params?: { organization_id?: string }) =>
    apiClient.assistant.messages.get(messageId, params),
  chat: (conversationId: string, data: ApiChatPromptRequest, params?: { organization_id?: string }) =>
    apiClient.assistant.messages.chat(conversationId, data, params),

  // Agents API
  agents: {
    list: (params?: {
      organization_id?: string;
      domain?: string;
      status?: string;
      skip?: number;
      limit?: number;
    }) => {
      const query = new URLSearchParams();
      if (params?.organization_id) query.append('organization_id', params.organization_id);
      if (params?.domain) query.append('domain', params.domain);
      if (params?.status) query.append('status', params.status);
      if (params?.skip !== undefined) query.append('skip', String(params.skip));
      if (params?.limit !== undefined) query.append('limit', String(params.limit));
      const qs = query.toString();
      return apiClient.get<ApiAgent[]>(qs ? `/agents?${qs}` : '/agents');
    },
    get: (id: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.get<ApiAgent>(`/agents/${id}${qs}`);
    },
    create: (data: {
      organization_id: string;
      created_by_user_id?: string;
      name: string;
      description: string;
      domain?: string;
      status?: string;
      system_instructions: string;
      require_approval?: boolean;
      tools?: string[];
      knowledge_source_ids?: string[];
    }) => apiClient.post<ApiAgent>('/agents', data),
    update: (
      id: string,
      data: {
        name?: string;
        description?: string;
        domain?: string;
        status?: string;
        system_instructions?: string;
        require_approval?: boolean;
      },
      params?: { organization_id?: string }
    ) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.patch<ApiAgent>(`/agents/${id}${qs}`, data);
    },
    delete: (id: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.delete(`/agents/${id}${qs}`);
    },
    listKnowledgeSources: (agentId: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.get<ApiKnowledgeSource[]>(`/agents/${agentId}/knowledge-sources${qs}`);
    },
    attachKnowledgeSource: (agentId: string, sourceId: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<ApiKnowledgeSource>(`/agents/${agentId}/knowledge-sources${qs}`, { source_id: sourceId });
    },
    detachKnowledgeSource: (agentId: string, sourceId: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.delete(`/agents/${agentId}/knowledge-sources/${sourceId}${qs}`);
    },
    listTools: (agentId: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.get<string[]>(`/agents/${agentId}/tools${qs}`);
    },
    attachTool: (agentId: string, toolName: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<{ agent_id: string; tool_name: string }>(`/agents/${agentId}/tools${qs}`, { tool_name: toolName });
    },
    detachTool: (agentId: string, toolName: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.delete(`/agents/${agentId}/tools/${encodeURIComponent(toolName)}${qs}`);
    },
  },

  // Agents top-level convenience methods
  createAgent: (data: {
    organization_id: string;
    created_by_user_id?: string;
    name: string;
    description: string;
    domain?: string;
    status?: string;
    system_instructions: string;
    require_approval?: boolean;
    tools?: string[];
    knowledge_source_ids?: string[];
  }) => apiClient.agents.create(data),
  getAgents: (params?: {
    organization_id?: string;
    domain?: string;
    status?: string;
    skip?: number;
    limit?: number;
  }) => apiClient.agents.list(params),
  getAgent: (id: string, params?: { organization_id?: string }) =>
    apiClient.agents.get(id, params),
  updateAgent: (
    id: string,
    data: {
      name?: string;
      description?: string;
      domain?: string;
      status?: string;
      system_instructions?: string;
      require_approval?: boolean;
    },
    params?: { organization_id?: string }
  ) => apiClient.agents.update(id, data, params),
  deleteAgent: (id: string, params?: { organization_id?: string }) =>
    apiClient.agents.delete(id, params),

  // Executions API
  executions: {
    create: (agentId: string, data: ApiAgentExecutionCreate) =>
      apiClient.post<ApiAgentExecution>(`/agents/${agentId}/executions`, data),
    listByAgent: (
      agentId: string,
      params?: {
        organization_id?: string;
        status?: string;
        skip?: number;
        limit?: number;
      }
    ) => {
      const searchParams = new URLSearchParams();
      if (params?.organization_id) searchParams.append('organization_id', params.organization_id);
      if (params?.status) searchParams.append('status', params.status);
      if (params?.skip !== undefined) searchParams.append('skip', String(params.skip));
      if (params?.limit !== undefined) searchParams.append('limit', String(params.limit));
      const qs = searchParams.toString() ? `?${searchParams.toString()}` : '';
      return apiClient.get<ApiAgentExecution[]>(`/agents/${agentId}/executions${qs}`);
    },
    get: (executionId: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.get<ApiAgentExecution>(`/executions/${executionId}${qs}`);
    },
    approve: (executionId: string, data: ApiApprovalRequest, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<ApiAgentExecution>(`/executions/${executionId}/approve${qs}`, data);
    },
    cancel: (executionId: string, data: ApiCancellationRequest, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<ApiAgentExecution>(`/executions/${executionId}/cancel${qs}`, data);
    },
  },

  // Workflows API
  workflows: {
    create: (data: ApiWorkflowCreate) =>
      apiClient.post<ApiWorkflow>('/workflows', data),
    list: (params: {
      organization_id: string;
      status?: string;
      skip?: number;
      limit?: number;
    }) => {
      const searchParams = new URLSearchParams();
      searchParams.append('organization_id', params.organization_id);
      if (params.status) searchParams.append('status', params.status);
      if (params.skip !== undefined) searchParams.append('skip', String(params.skip));
      if (params.limit !== undefined) searchParams.append('limit', String(params.limit));
      return apiClient.get<ApiWorkflow[]>(`/workflows?${searchParams.toString()}`);
    },
    get: (id: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.get<ApiWorkflow>(`/workflows/${id}${qs}`);
    },
    update: (id: string, data: ApiWorkflowUpdate, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.patch<ApiWorkflow>(`/workflows/${id}${qs}`, data);
    },
    toggleStatus: (id: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<ApiWorkflow>(`/workflows/${id}/toggle-status${qs}`, {});
    },
    delete: (id: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.delete(`/workflows/${id}${qs}`);
    },
    replaceSteps: (id: string, steps: ApiWorkflowStepCreate[], params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.put<ApiWorkflow>(`/workflows/${id}/steps${qs}`, steps);
    },
    execute: (id: string, data?: { triggered_by_user_id?: string }, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<ApiWorkflowExecution>(`/workflows/${id}/execute${qs}`, data || {});
    },
    listExecutions: (workflowId: string, params?: { organization_id?: string; skip?: number; limit?: number }) => {
      const searchParams = new URLSearchParams();
      if (params?.organization_id) searchParams.append('organization_id', params.organization_id);
      if (params?.skip !== undefined) searchParams.append('skip', String(params.skip));
      if (params?.limit !== undefined) searchParams.append('limit', String(params.limit));
      const qs = searchParams.toString() ? `?${searchParams.toString()}` : '';
      return apiClient.get<ApiWorkflowExecution[]>(`/workflows/${workflowId}/executions${qs}`);
    },
    getExecution: (executionId: string, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.get<ApiWorkflowExecution>(`/workflows/executions/${executionId}${qs}`);
    },
    approveExecution: (executionId: string, data: { user_id: string }, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<ApiWorkflowExecution>(`/workflows/executions/${executionId}/approve${qs}`, data);
    },
    cancelExecution: (executionId: string, data: { user_id?: string; reason?: string }, params?: { organization_id?: string }) => {
      const qs = params?.organization_id ? `?organization_id=${encodeURIComponent(params.organization_id)}` : '';
      return apiClient.post<ApiWorkflowExecution>(`/workflows/executions/${executionId}/cancel${qs}`, data);
    },
  },
};
