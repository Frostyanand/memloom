using System;
using System.Collections.Generic;
using JarvisMemory;

class P
{
    static int Main(string[] a)
    {
        // args: url token workspace
        var mf = new MemFabClient("Portable_Agentic-dev-kit", a[0], a[1], a[2]);
        mf.CreateTask("dev/csharp", "C# task", "tk_cs");
        string sid = mf.OpenStream("dev/csharp", "coding_session", "tk_cs", "cs", null);
        mf.Log(sid, "user", "from the C# client", null, null);
        var meta = new Dictionary<string, object> { { "tool_name", "write" } };
        var args = new Dictionary<string, object> { { "path", "cs/app.cs" } };
        meta["args"] = args;
        mf.Log(sid, "tool_call", "", meta, null);
        for (int i = 0; i < 60; i++) mf.Log(sid, "assistant", "line " + i, null, null);
        if (!mf.Flush(15000)) { Console.WriteLine("FLUSH TIMEOUT"); return 2; }
        var ctx = mf.Context("resume_task", "tk_cs", null, 0);
        string text = Convert.ToString(ctx["packet_text"]);
        if (text.IndexOf("cs/app.cs") < 0 || text.IndexOf("C# task") < 0) { Console.WriteLine("BAD CONTEXT: " + text); return 3; }
        var rc = mf.Recall("C# client", 0);
        if (((System.Collections.ArrayList)rc["items"]).Count == 0) { Console.WriteLine("NO RECALL"); return 4; }
        var mem = mf.Remember("dev/csharp", "decision", "Decided to use Newtonsoft for JSON handling in the C# proxy.", "user");
        if (Convert.ToString(mem["trust"]) != "S0") { Console.WriteLine("BAD REMEMBER"); return 8; }
        var rc2 = mf.Recall("JSON handling C# proxy Newtonsoft", 0);
        var items2 = (System.Collections.ArrayList)rc2["items"];
        if (items2.Count == 0) { Console.WriteLine("NO MEMORY RECALL"); return 9; }
        var used = new List<string>(); used.Add(Convert.ToString(mem["mem_id"]));
        mf.Feedback(used);
        var fixd = mf.Correct(Convert.ToString(mem["mem_id"]), "Decided to use System.Web.Script.Serialization for JSON in the C# proxy.", null);
        if (Convert.ToString(fixd["trust"]) != "S0") { Console.WriteLine("BAD CORRECT"); return 10; }
        try { mf.OpenStream("buddy", "chat", null, null, null); Console.WriteLine("EXPECTED DENIAL"); return 5; }
        catch (MemFabException e) { if (e.Status != 403) { Console.WriteLine("WRONG STATUS " + e.Status); return 6; } }
        // dead server: Log must not throw and must spool
        var dead = new MemFabClient("Portable_Agentic-dev-kit", "http://127.0.0.1:1", a[1], a[2]);
        dead.Log(sid, "user", "spooled", null, "cs-spool-1");
        dead.Flush(20000);
        if (mf.Warnings.Count > 0) { Console.WriteLine("WARN " + mf.Warnings[0]); return 7; }
        Console.WriteLine("OK");
        return 0;
    }
}
