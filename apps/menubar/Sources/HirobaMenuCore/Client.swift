import Foundation

public enum FetchError: Error, Equatable, CustomStringConvertible {
    case config(String)
    case unreachable(String)
    case unauthorized
    case forbidden
    case tooOld
    case http(Int)
    case badReply

    public var description: String {
        switch self {
        case .config(let why): return why
        case .unreachable(let why): return "Can't reach the hub: \(why)"
        case .unauthorized: return "The hub refused this Mac's key: board.py key status says where it is; if the Mac was revoked, pair it again"
        case .forbidden: return "The hub doesn't let this Mac in: allow it, or pair it with board.py pair"
        case .tooOld: return "This hub is older than 0.23.0: update it to see its state here"
        case .http(let code): return "The hub answered \(code)"
        case .badReply: return "The hub's answer couldn't be read"
        }
    }

    /// The error for an HTTP status other than 200.
    public static func status(_ code: Int) -> FetchError {
        switch code {
        case 401: return .unauthorized
        case 403: return .forbidden
        case 404: return .tooOld
        default: return .http(code)
        }
    }
}

public enum Client {
    /// The request for the summary. The key goes in the Authorization header only, never in the URL.
    public static func request(_ config: HubConfig, timeout: TimeInterval = 10) -> URLRequest {
        var r = URLRequest(url: config.url.appendingPathComponent("api/summary"), cachePolicy: .reloadIgnoringLocalCacheData,
                           timeoutInterval: timeout)
        if !config.token.isEmpty {
            r.setValue("Bearer \(config.token)", forHTTPHeaderField: "Authorization")
        }
        return r
    }

    public static func decode(status: Int, body: Data) -> Result<Summary, FetchError> {
        guard status == 200 else { return .failure(.status(status)) }
        guard let s = try? JSONDecoder().decode(Summary.self, from: body) else { return .failure(.badReply) }
        return .success(s)
    }

    /// This Mac's hub straight, never through a proxy and never redirected (either could take the key elsewhere); a hub
    /// elsewhere as the system says.
    static var direct: URLSession { NoRedirect.session }  // no proxy, no redirect

    public static func fetch(_ config: HubConfig, session: URLSession? = nil) async -> Result<Summary, FetchError> {
        if let why = config.clearKeyProblem { return .failure(.config(why)) }  // nothing is sent
        do {
            let (data, resp) = try await (session ?? (config.local ? direct : .shared)).data(for: request(config))
            return decode(status: (resp as? HTTPURLResponse)?.statusCode ?? 0, body: data)
        } catch {
            // Whatever listened may be gone (a hub restart): it proves again before the next key goes there.
            KeyStore.forgetProofs()
            return .failure(.unreachable(error.localizedDescription))
        }
    }
}
