// MemFabClient.cs - single-file client for the Jarvis Memory Fabric (plan 20.1).
// Compiles with the .NET Framework 4.x csc.exe (C# 5):
//   csc /target:library /out:MemFabClient.dll /r:System.Web.Extensions.dll MemFabClient.cs
// Usage:
//   var mf = new MemFabClient("Portable_Agentic-dev-kit");
//   string sid = mf.OpenStream("dev/jarvis", "coding_session", "tk_1", "title", null);
//   mf.Log(sid, "user", "hello", null, null);         // never throws, non-blocking
//   var ctx = mf.Context("resume_task", "tk_1", null, 0);
using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;

namespace JarvisMemory
{
    public class MemFabException : Exception
    {
        public int Status;
        public string Code;
        public MemFabException(int status, string code, string message) : base(status + " " + code + ": " + message)
        {
            Status = status; Code = code;
        }
    }

    public class MemFabClient : IDisposable
    {
        private readonly string _clientId;
        private readonly string _baseUrl;
        private readonly string _token;
        private readonly string _workspace;
        private readonly JavaScriptSerializer _json = new JavaScriptSerializer { MaxJsonLength = int.MaxValue };
        private readonly Queue<Dictionary<string, object>> _queue = new Queue<Dictionary<string, object>>();
        private readonly object _qLock = new object();
        private readonly Dictionary<string, int> _counters = new Dictionary<string, int>();
        private readonly Thread _thread;
        private volatile bool _stop;
        private int _pending;
        public readonly List<string> Warnings = new List<string>();
        public int TimeoutMs = 2000;
        public int ContextTimeoutMs = 5000;
        public int BatchSize = 50;
        public int BatchMs = 100;

        public MemFabClient(string clientId) : this(clientId, null, null, null) { }

        public MemFabClient(string clientId, string baseUrl, string token, string workspace)
        {
            _clientId = clientId;
            _baseUrl = (baseUrl ?? Environment.GetEnvironmentVariable("MEMFAB_URL") ?? "http://127.0.0.1:11442").TrimEnd('/');
            _workspace = workspace ?? FindWorkspace();
            _token = token ?? Environment.GetEnvironmentVariable("MEMFAB_TOKEN") ?? ReadToken();
            _thread = new Thread(Loop) { IsBackground = true, Name = "memfab-log" };
            _thread.Start();
        }

        private static string FindWorkspace()
        {
            string env = Environment.GetEnvironmentVariable("MEMFAB_WORKSPACE");
            if (!string.IsNullOrEmpty(env)) return env;
            string root = Environment.GetEnvironmentVariable("MEMFAB_FABRIC_ROOT");
            if (!string.IsNullOrEmpty(root)) return Path.Combine(root, "workspaces", "memory-fabric");
            string dir = Directory.GetCurrentDirectory();
            while (!string.IsNullOrEmpty(dir))
            {
                if (Directory.Exists(Path.Combine(dir, "core")) && Directory.Exists(Path.Combine(dir, "modules")))
                    return Path.Combine(dir, "workspaces", "memory-fabric");
                string ws = Path.Combine(dir, "workspaces", "memory-fabric");
                if (Directory.Exists(ws)) return ws;
                var parent = Directory.GetParent(dir);
                dir = parent == null ? null : parent.FullName;
            }
            return null;
        }

        private string ReadToken()
        {
            try
            {
                if (_workspace == null) return "";
                string f = Path.Combine(_workspace, "clients", _clientId + ".token");
                return File.Exists(f) ? File.ReadAllText(f).Trim() : "";
            }
            catch { return ""; }
        }

        // ------------------------------------------------------------------ http
        private Dictionary<string, object> Request(string method, string path, object body, int timeoutMs)
        {
            var req = (HttpWebRequest)WebRequest.Create(_baseUrl + path);
            req.Method = method;
            req.Timeout = timeoutMs;
            req.ReadWriteTimeout = timeoutMs;
            req.ContentType = "application/json";
            req.Headers["Authorization"] = "Bearer " + (_token ?? "");
            if (body != null)
            {
                byte[] data = Encoding.UTF8.GetBytes(_json.Serialize(body));
                req.ContentLength = data.Length;
                using (var s = req.GetRequestStream()) s.Write(data, 0, data.Length);
            }
            try
            {
                using (var resp = (HttpWebResponse)req.GetResponse())
                using (var rd = new StreamReader(resp.GetResponseStream(), Encoding.UTF8))
                {
                    string txt = rd.ReadToEnd();
                    if (string.IsNullOrEmpty(txt)) return new Dictionary<string, object>();
                    return _json.Deserialize<Dictionary<string, object>>(txt);
                }
            }
            catch (WebException we)
            {
                var hr = we.Response as HttpWebResponse;
                if (hr == null) throw;
                string code = "http_error", msg = we.Message;
                try
                {
                    using (var rd = new StreamReader(hr.GetResponseStream(), Encoding.UTF8))
                    {
                        var d = _json.Deserialize<Dictionary<string, object>>(rd.ReadToEnd());
                        var e = d != null && d.ContainsKey("error") ? d["error"] as Dictionary<string, object> : null;
                        if (e != null) { code = Convert.ToString(e["code"]); msg = Convert.ToString(e["message"]); }
                    }
                }
                catch { }
                throw new MemFabException((int)hr.StatusCode, code, msg);
            }
        }

        // ------------------------------------------------------------------ streams
        public string OpenStream(string ns, string kind, string taskId, string title, string externalRef)
        {
            var b = new Dictionary<string, object> { { "namespace", ns }, { "kind", kind } };
            if (taskId != null) b["task_id"] = taskId;
            if (title != null) b["title"] = title;
            if (externalRef != null) b["external_ref"] = externalRef;
            return Convert.ToString(Request("POST", "/v1/streams", b, TimeoutMs)["stream_id"]);
        }

        public Dictionary<string, object> CloseStream(string streamId, string status)
        {
            Flush(10000);
            return Request("POST", "/v1/streams/" + streamId + "/close",
                new Dictionary<string, object> { { "status", status ?? "closed" } }, TimeoutMs);
        }

        // ------------------------------------------------------------------ logging (never throws)
        public void Log(string streamId, string role, string content, Dictionary<string, object> meta, string idemKey)
        {
            try
            {
                string kind = role == "tool_call" ? "tool_call" : (role == "tool_result" ? "tool_result" : "message");
                if (idemKey == null)
                {
                    int n;
                    lock (_counters)
                    {
                        _counters.TryGetValue(streamId, out n);
                        n++;
                        _counters[streamId] = n;
                    }
                    idemKey = _clientId + ":" + streamId + ":" + System.Diagnostics.Process.GetCurrentProcess().Id + ":" + n;
                }
                var ev = new Dictionary<string, object>
                {
                    { "stream_id", streamId }, { "role", role }, { "kind", kind },
                    { "content", content ?? "" }, { "idem_key", idemKey }
                };
                if (meta != null) ev["meta"] = meta;
                lock (_qLock) { _queue.Enqueue(ev); _pending++; }
            }
            catch (Exception e) { lock (Warnings) Warnings.Add("log failed: " + e.Message); }
        }

        public bool Flush(int timeoutMs)
        {
            DateTime end = DateTime.UtcNow.AddMilliseconds(timeoutMs);
            while (DateTime.UtcNow < end)
            {
                lock (_qLock) { if (_pending == 0) return true; }
                Thread.Sleep(10);
            }
            return false;
        }

        private void Loop()
        {
            while (!_stop)
            {
                var batch = new List<Dictionary<string, object>>();
                DateTime end = DateTime.UtcNow.AddMilliseconds(BatchMs);
                while (batch.Count < BatchSize)
                {
                    lock (_qLock) { if (_queue.Count > 0) batch.Add(_queue.Dequeue()); }
                    if (batch.Count == 0) { Thread.Sleep(20); if (_stop) return; continue; }
                    if (DateTime.UtcNow >= end) break;
                    lock (_qLock) { if (_queue.Count == 0) { Thread.Sleep(5); } }
                }
                if (batch.Count == 0) continue;
                try { SendBatch(batch); }
                finally { lock (_qLock) { _pending -= batch.Count; } }
            }
        }

        private void SendBatch(List<Dictionary<string, object>> batch)
        {
            var body = new Dictionary<string, object> { { "events", batch } };
            int[] delays = { 0, 100, 300, 900 };
            foreach (int d in delays)
            {
                if (d > 0) Thread.Sleep(d);
                try { Request("POST", "/v1/events", body, TimeoutMs); return; }
                catch (MemFabException me)
                {
                    if (me.Status == 400 || me.Status == 401 || me.Status == 403 || me.Status == 404 || me.Status == 409 || me.Status == 413 || me.Status == 423)
                    { lock (Warnings) Warnings.Add("log dropped: " + me.Message); return; }
                }
                catch (Exception) { }
            }
            Spool(body);
        }

        private void Spool(Dictionary<string, object> body)
        {
            try
            {
                if (_workspace == null) { lock (Warnings) Warnings.Add("no workspace to spool into"); return; }
                string dir = Path.Combine(_workspace, "spool");
                Directory.CreateDirectory(dir);
                string name = _clientId + "-" + System.Diagnostics.Process.GetCurrentProcess().Id + "-" +
                              DateTime.UtcNow.Ticks.ToString("D19") + Guid.NewGuid().ToString("N").Substring(0, 8) + ".jsonl";
                File.WriteAllText(Path.Combine(dir, name), _json.Serialize(body) + "\n", new UTF8Encoding(false));
            }
            catch (Exception e) { lock (Warnings) Warnings.Add("spool failed: " + e.Message); }
        }

        // ------------------------------------------------------------------ retrieval
        public Dictionary<string, object> Context(string intent, string taskId, string routineId, int budget)
        {
            var b = new Dictionary<string, object> { { "intent", intent } };
            if (taskId != null) b["task_id"] = taskId;
            if (routineId != null) b["routine_id"] = routineId;
            if (budget > 0) b["budget"] = budget;
            return Request("POST", "/v1/context", b, ContextTimeoutMs);
        }

        public Dictionary<string, object> Recall(string query, int budget)
        {
            var b = new Dictionary<string, object> { { "query", query } };
            if (budget > 0) b["budget"] = budget;
            return Request("POST", "/v1/recall", b, ContextTimeoutMs);
        }

        public Dictionary<string, object> Expand(string id, string depth)
        {
            return Request("GET", "/v1/memories/" + id + "?depth=" + (depth ?? "item"), null, TimeoutMs);
        }

        public Dictionary<string, object> Remember(string ns, string subtype, string text, string origin)
        {
            var b = new Dictionary<string, object> { { "namespace", ns }, { "subtype", subtype }, { "text", text } };
            if (origin != null) b["origin"] = origin;
            return Request("POST", "/v1/memories", b, TimeoutMs);
        }

        public Dictionary<string, object> Correct(string id, string newText, string reason)
        {
            var b = new Dictionary<string, object> { { "new_text", newText } };
            if (reason != null) b["reason"] = reason;
            return Request("POST", "/v1/memories/" + id + "/correct", b, TimeoutMs);
        }

        public Dictionary<string, object> Feedback(List<string> used)
        {
            var b = new Dictionary<string, object> { { "used", used ?? new List<string>() }, { "intent", "recall" } };
            return Request("POST", "/v1/feedback", b, TimeoutMs);
        }

        // ------------------------------------------------------------------ tasks & routines
        public Dictionary<string, object> CreateTask(string ns, string title, string taskId)
        {
            var b = new Dictionary<string, object> { { "namespace", ns }, { "title", title } };
            if (taskId != null) b["task_id"] = taskId;
            return Request("POST", "/v1/tasks", b, TimeoutMs);
        }

        public Dictionary<string, object> TaskOps(string taskId, List<Dictionary<string, object>> ops)
        {
            return Request("PATCH", "/v1/tasks/" + taskId, new Dictionary<string, object> { { "ops", ops } }, TimeoutMs);
        }

        public Dictionary<string, object> Checkpoint(string taskId, string streamId, string note)
        {
            var b = new Dictionary<string, object>();
            if (streamId != null) b["stream_id"] = streamId;
            if (note != null) b["note"] = note;
            return Request("POST", "/v1/tasks/" + taskId + "/checkpoint", b, ContextTimeoutMs);
        }

        public Dictionary<string, object> RoutineStart(string routineId)
        {
            return Request("POST", "/v1/routines/" + routineId + "/runs", new Dictionary<string, object>(), ContextTimeoutMs);
        }

        public Dictionary<string, object> RoutineFinish(string routineId, string streamId, string status,
            Dictionary<string, object> cursor, List<Dictionary<string, object>> carryOver)
        {
            Flush(10000);
            var b = new Dictionary<string, object> { { "status", status ?? "ok" } };
            b["cursor"] = cursor ?? new Dictionary<string, object>();
            b["carry_over"] = carryOver ?? new List<Dictionary<string, object>>();
            return Request("POST", "/v1/routines/" + routineId + "/runs/" + streamId + "/finish", b, TimeoutMs);
        }

        public Dictionary<string, object> Health() { return Request("GET", "/health", null, TimeoutMs); }

        public void Dispose() { Flush(5000); _stop = true; }
    }
}
