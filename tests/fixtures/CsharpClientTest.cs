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
