/**
 * API Communication Module
 * Handles all HTTP requests to the Python backend
 */

// The page is normally served by the Flask server itself, so the API lives on
// the same origin (whatever host / port that is). Opening index.html straight
// from disk falls back to the default local server.
const getServerBaseURL = () => {
    if (window.location.protocol === 'http:' || window.location.protocol === 'https:') {
        return window.location.origin;
    }
    return 'http://localhost:5000';
};

const SERVER_BASE_URL = getServerBaseURL();
const API_BASE_URL = `${SERVER_BASE_URL}/api`;
const API_KEY_STORAGE = 'voter_api_key';

class API {
    static getApiKey() {
        try { return localStorage.getItem(API_KEY_STORAGE) || ''; } catch (e) { return ''; }
    }

    static setApiKey(key) {
        try { localStorage.setItem(API_KEY_STORAGE, key || ''); } catch (e) { /* ignore */ }
    }

    /**
     * fetch() wrapper: adds the API key (if the server uses one), asks for it
     * once when the server answers 401, and turns error replies into Errors.
     */
    static async request(path, options = {}, retried = false) {
        const headers = Object.assign({}, options.headers || {});
        const key = API.getApiKey();
        if (key) headers['X-API-Key'] = key;

        let response;
        try {
            response = await fetch(`${API_BASE_URL}${path}`, Object.assign({}, options, { headers }));
        } catch (error) {
            throw new Error('Cannot connect to server. Please ensure the Python server is running.');
        }

        const contentType = response.headers.get('content-type') || '';
        if (!contentType.includes('application/json')) {
            throw new Error('Server returned an unexpected response. Is the backend server running?');
        }
        const data = await response.json();

        // Ask for a key only when THIS server says it has API_KEYS switched on
        if (response.status === 401 && data.error_code === 'UNAUTHORIZED' && !retried) {
            const entered = window.prompt('This server has an API key set (API_KEYS in .env). Enter the key:');
            if (entered) {
                API.setApiKey(entered.trim());
                return API.request(path, options, true);
            }
        }
        if (!response.ok) {
            throw new Error(data.error || data.message || `Request failed (${response.status})`);
        }
        return data;
    }

    /** Upload PDF file */
    static async uploadPDF(file) {
        const formData = new FormData();
        formData.append('file', file);
        return API.request('/upload-pdf', { method: 'POST', body: formData });
    }

    /** Store extraction settings, returns { configId } */
    static async configureExtraction(config) {
        return API.request('/configure-extraction', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(config)
        });
    }

    /** Start extraction in the background, returns { taskId } */
    static async startExtraction(configId) {
        return API.request('/extract-grid-async', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ configId })
        });
    }

    /** Status of a background task: { status, progress, message, result, error } */
    static async getTaskStatus(taskId) {
        return API.request(`/task-status/${taskId}`);
    }

    /**
     * Run an extraction to the end, reporting progress on the way.
     * Long PDFs never hit a browser / proxy request timeout this way.
     *
     * @param {string} configId
     * @param {(progress:number, message:string)=>void} onProgress
     * @returns {Promise<{excelId, recordsExtracted, extractedData, stats}>}
     */
    static async extractGrid(configId, onProgress) {
        const { taskId } = await API.startExtraction(configId);
        let failures = 0;
        while (true) {
            await new Promise(resolve => setTimeout(resolve, 700));
            let task;
            try {
                task = await API.getTaskStatus(taskId);
                failures = 0;
            } catch (error) {
                if (++failures >= 8) throw error;   // tolerate short network hiccups
                continue;
            }
            if (onProgress) onProgress(task.progress || 0, task.message || '');
            if (task.status === 'completed') return task.result;
            if (task.status === 'failed') throw new Error(task.error || 'Extraction failed');
        }
    }

    /** Download Excel file */
    static downloadExcel(excelId) {
        const key = API.getApiKey();
        const query = key ? `?key=${encodeURIComponent(key)}` : '';
        window.open(`${API_BASE_URL}/download-excel/${excelId}${query}`, '_blank');
    }

    /** Check server health */
    static async checkHealth() {
        try {
            const response = await fetch(`${SERVER_BASE_URL}/health`);
            const data = await response.json();
            return data.status === 'ok';
        } catch (error) {
            return false;
        }
    }
}
