$ErrorActionPreference = 'Stop'

$code = @'
using System;
using System.Globalization;
using System.Speech.Recognition;

public static class WakeListener {
    public static int Run() {
        var culture = new CultureInfo("en-US");
        using (var rec = new SpeechRecognitionEngine(culture)) {
            var wakeChoices = new Choices(new string[] {
                "freefall",
                "free fall",
                "hey freefall",
                "hey free fall",
                "freefall stop",
                "free fall stop",
                "stop freefall",
                "stop free fall"
            });
            var gb = new GrammarBuilder(wakeChoices) { Culture = culture };
            var wakeGrammar = new Grammar(gb) { Name = "wake" };
            rec.LoadGrammar(wakeGrammar);

            // Dictation grammar absorbs unrelated room speech so it is not forced into "freefall"
            var dict = new DictationGrammar() { Name = "dict" };
            rec.LoadGrammar(dict);

            rec.BabbleTimeout = TimeSpan.Zero;
            rec.InitialSilenceTimeout = TimeSpan.Zero;
            rec.SetInputToDefaultAudioDevice();

            rec.SpeechRecognized += (sender, e) => {
                if (e.Result == null || e.Result.Grammar == null) return;
                if (e.Result.Grammar.Name != "wake") return;
                var txt = e.Result.Text.ToLowerInvariant();
                var conf = e.Result.Confidence;
                if (conf >= 0.55f) {
                    if (txt.Contains("stop")) {
                        Console.Out.WriteLine(string.Format(CultureInfo.InvariantCulture, "STOP {0:0.000} {1}", conf, txt));
                    } else {
                        Console.Out.WriteLine(string.Format(CultureInfo.InvariantCulture, "WAKE {0:0.000} {1}", conf, txt));
                    }
                    Console.Out.Flush();
                }
            };

            rec.RecognizeAsync(RecognizeMode.Multiple);
            Console.Out.WriteLine("READY");
            Console.Out.Flush();

            while (true) {
                var line = Console.In.ReadLine();
                if (line == null || line.Trim() == "quit") break;
            }

            rec.RecognizeAsyncCancel();
        }
        return 0;
    }
}
'@

Add-Type -TypeDefinition $code -ReferencedAssemblies @('System.Speech')
[WakeListener]::Run()
