#import <Foundation/Foundation.h>
#import <Speech/Speech.h>

// Tiny native macOS Chinese/English Speech-to-Text CLI (Objective-C, zero Swift SDK dependency).
// Usage: ./apple_asr <audio.wav> [zh-CN]

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        if (argc < 2) {
            fprintf(stderr, "Usage: apple_asr <wav_path> [locale]\n");
            return 2;
        }
        NSString *path = [NSString stringWithUTF8String:argv[1]];
        NSString *localeId = (argc >= 3) ? [NSString stringWithUTF8String:argv[2]] : @"zh-CN";
        NSURL *url = [NSURL fileURLWithPath:path];

        dispatch_semaphore_t authSem = dispatch_semaphore_create(0);
        __block SFSpeechRecognizerAuthorizationStatus authStatus = SFSpeechRecognizerAuthorizationStatusNotDetermined;
        [SFSpeechRecognizer requestAuthorization:^(SFSpeechRecognizerAuthorizationStatus status) {
            authStatus = status;
            dispatch_semaphore_signal(authSem);
        }];
        dispatch_semaphore_wait(authSem, dispatch_time(DISPATCH_TIME_NOW, 10 * NSEC_PER_SEC));

        if (authStatus != SFSpeechRecognizerAuthorizationStatusAuthorized) {
            fprintf(stderr, "SPEECH_AUTH_DENIED:%ld\n", (long)authStatus);
            return 3;
        }

        SFSpeechRecognizer *recognizer =
            [[SFSpeechRecognizer alloc] initWithLocale:[NSLocale localeWithLocaleIdentifier:localeId]];
        if (!recognizer || !recognizer.isAvailable) {
            fprintf(stderr, "SPEECH_UNAVAILABLE\n");
            return 4;
        }

        SFSpeechURLRecognitionRequest *req = [[SFSpeechURLRecognitionRequest alloc] initWithURL:url];
        req.shouldReportPartialResults = NO;
        if (@available(macOS 13.0, *)) {
            req.addsPunctuation = YES;
        }

        dispatch_semaphore_t recSem = dispatch_semaphore_create(0);
        __block NSString *finalText = @"";
        __block NSString *errMsg = @"";

        SFSpeechRecognitionTask *task = [recognizer recognitionTaskWithRequest:req
            resultHandler:^(SFSpeechRecognitionResult * _Nullable result, NSError * _Nullable error) {
                if (result) {
                    finalText = result.bestTranscription.formattedString ?: @"";
                    if (result.isFinal) {
                        dispatch_semaphore_signal(recSem);
                    }
                }
                if (error) {
                    errMsg = error.localizedDescription ?: @"unknown";
                    dispatch_semaphore_signal(recSem);
                }
            }];

        long waited = dispatch_semaphore_wait(recSem, dispatch_time(DISPATCH_TIME_NOW, 15 * NSEC_PER_SEC));
        if (waited != 0) {
            [task cancel];
            if (finalText.length == 0) {
                fprintf(stderr, "SPEECH_TIMEOUT\n");
                return 5;
            }
        }

        if (finalText.length == 0 && errMsg.length > 0) {
            fprintf(stderr, "SPEECH_ERROR:%s\n", errMsg.UTF8String);
            return 6;
        }
        printf("%s\n", finalText.UTF8String);
        return 0;
    }
}
