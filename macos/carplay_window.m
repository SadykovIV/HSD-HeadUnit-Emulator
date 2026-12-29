// A desktop-independent ScreenCaptureKit stream. No display or audio capture.
// All C entry points run on Qt's GUI thread. SCStream hands off just its latest buffer.
#import <AppKit/AppKit.h>
#import <ApplicationServices/ApplicationServices.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>

static id attribute(AXUIElementRef element, CFStringRef name) {
    CFTypeRef result = NULL;
    if (!element || AXUIElementCopyAttributeValue(element, name, &result)) return nil;
    return CFBridgingRelease(result);
}

static NSArray *children(id element) {
    return attribute((__bridge AXUIElementRef)element, kAXChildrenAttribute);
}

static BOOL pressCarPlayMenu(pid_t pid) {
    AXUIElementRef app = AXUIElementCreateApplication(pid);
    AXUIElementSetMessagingTimeout(app, 0.3);
    id bar = attribute(app, kAXMenuBarAttribute);
    CFRelease(app);
    for (id item in children(bar)) {
        for (id menu in children(item)) {
            for (id child in children(menu)) {
                AXUIElementRef entry = (__bridge AXUIElementRef)child;
                NSString *title = attribute(entry, kAXTitleAttribute);
                if ([title isEqual:@"CarPlay Simulator"] || [title isEqual:@"CarPlay Simulator…"]) {
                    return [attribute(entry, kAXEnabledAttribute) boolValue] &&
                           AXUIElementPerformAction(entry, kAXPressAction) == kAXErrorSuccess;
                }
            }
        }
    }
    return NO;
}

static CGRect windowBounds(CGWindowID number, pid_t pid) {
    NSArray *info = CFBridgingRelease(CGWindowListCopyWindowInfo(kCGWindowListOptionIncludingWindow, number));
    NSDictionary *entry = info.firstObject;
    CGRect rect;
    if ([entry[(__bridge NSString *)kCGWindowOwnerPID] intValue] != pid ||
        [entry[(__bridge NSString *)kCGWindowNumber] unsignedIntValue] != number ||
        !CGRectMakeWithDictionaryRepresentation((__bridge CFDictionaryRef)entry[(__bridge NSString *)kCGWindowBounds], &rect))
        return CGRectZero;
    return rect;
}

static CGRect axBounds(AXUIElementRef window) {
    id pos = attribute(window, kAXPositionAttribute);
    id size = attribute(window, kAXSizeAttribute);
    CGRect rect;
    if (!pos || !size ||
        !AXValueGetValue((__bridge AXValueRef)pos, kAXValueCGPointType, &rect.origin) ||
        !AXValueGetValue((__bridge AXValueRef)size, kAXValueCGSizeType, &rect.size)) return CGRectZero;
    return rect;
}

// Use public AX attributes only. Never reposition another Device Hub document on ambiguity.
static id matchingWindow(SCWindow *source, CGRect bounds) {
    AXUIElementRef app = AXUIElementCreateApplication(source.owningApplication.processID);
    AXUIElementSetMessagingTimeout(app, 0.3);
    NSArray *windows = attribute(app, kAXWindowsAttribute);
    CFRelease(app);
    id match = nil;
    for (id object in windows) {
        AXUIElementRef window = (__bridge AXUIElementRef)object;
        if (!CGRectEqualToRect(axBounds(window), bounds)) continue;
        if (source.title.length && ![source.title isEqual:attribute(window, kAXTitleAttribute)]) continue;
        if (match) return nil;
        match = object;
    }
    return match;
}

static void setBounds(AXUIElementRef window, CGRect before, CGRect target) {
    if (!CGSizeEqualToSize(before.size, target.size)) {
        AXValueRef value = AXValueCreate(kAXValueCGSizeType, &target.size);
        AXUIElementSetAttributeValue(window, kAXSizeAttribute, value);
        CFRelease(value);
    }
    if (!CGPointEqualToPoint(before.origin, target.origin)) {
        AXValueRef value = AXValueCreate(kAXValueCGPointType, &target.origin);
        AXUIElementSetAttributeValue(window, kAXPositionAttribute, value);
        CFRelease(value);
    }
}

@interface HSDWindow : NSObject <SCStreamDelegate, SCStreamOutput> {
@public
    CVPixelBufferRef latest;
    BOOL closed;
    NSInteger failure;
}
@property NSURL *url;  // nil is limited to this process for the macOS integration test
@property NSRunningApplication *owner;
@property NSArray<SCWindow *> *candidates;
@property NSString *listing;
@property BOOL scanning;
@property SCStream *stream;
@property SCWindow *source;
@property id axWindow;
@property CGRect original;
@property CGRect placed;
@property CGRect lastHostFrame;
@property int matchAttempts;
@property BOOL presented;
@property double titleFraction;
@property CGSize pixels;
@property NSInteger eventNumber;
@property NSWindow *host;
@property NSWindowLevel level;
- (void)beginClick;
- (void)endClick;
@end

@implementation HSDWindow
- (void)stream:(SCStream *)stream didStopWithError:(NSError *)error {
    @synchronized (self) { if (!closed) failure = error.code ?: -1; }
}

- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sample ofType:(SCStreamOutputType)type {
    if (type != SCStreamOutputTypeScreen || !CMSampleBufferIsValid(sample)) return;
    NSArray *attachments = (__bridge NSArray *)CMSampleBufferGetSampleAttachmentsArray(sample, false);
    NSNumber *status = attachments.firstObject[SCStreamFrameInfoStatus];
    if (!status || status.integerValue != SCFrameStatusComplete) return;
    CVPixelBufferRef buffer = CMSampleBufferGetImageBuffer(sample);
    if (!buffer || CVPixelBufferGetPixelFormatType(buffer) != kCVPixelFormatType_32BGRA) return;
    @synchronized (self) {
        if (closed) return;
        CVPixelBufferRelease(latest);
        latest = CVPixelBufferRetain(buffer);
    }
}

// A standard AppKit view may discard the first click in an inactive window.
// Keep HSD visually above the source while the source receives this gesture.
- (void)beginClick {
    if (!self.axWindow || self.host || !NSApp.keyWindow) return;
    self.host = NSApp.keyWindow;
    self.level = self.host.level;
    self.host.level = MAX(self.level, NSFloatingWindowLevel);
    AXUIElementRef window = (__bridge AXUIElementRef)self.axWindow;
    [self.owner activateWithOptions:0];
    AXUIElementSetAttributeValue(window, kAXMainAttribute, kCFBooleanTrue);
    AXUIElementPerformAction(window, kAXRaiseAction);
}

- (void)endClick {
    if (!self.host) return;
    if (!self.owner.terminated && NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier == self.owner.processIdentifier) {
        [NSApp activateIgnoringOtherApps:YES];
        [self.host makeKeyAndOrderFront:nil];
    }
    self.host.level = self.level;
    self.host = nil;
}

- (void)finish {
    [self endClick];
    @synchronized (self) {
        closed = YES;
        CVPixelBufferRelease(latest);
        latest = NULL;
    }
    if (self.stream) {
        [self.stream removeStreamOutput:self type:SCStreamOutputTypeScreen error:nil];
        [self.stream stopCaptureWithCompletionHandler:nil];
        self.stream = nil;
    }
    if (self.axWindow && !CGRectIsEmpty(self.placed)) {
        AXUIElementRef window = (__bridge AXUIElementRef)self.axWindow;
        CGRect current = axBounds(window);
        if (CGRectEqualToRect(current, self.placed)) setBounds(window, current, self.original);
    }
}

- (void)scan {
    if (self.scanning || self.stream) return;
    if (self.url) {
        self.owner = nil;
        for (NSRunningApplication *app in NSWorkspace.sharedWorkspace.runningApplications) {
            if ([app.bundleURL.URLByResolvingSymlinksInPath.path isEqual:self.url.path] && !app.terminated) {
                self.owner = app;
                break;
            }
        }
        if (!self.owner) { self.listing = @"[]"; self.candidates = @[]; return; }
    } else {
        self.owner = NSRunningApplication.currentApplication;
    }
    self.scanning = YES;
    void (^done)(SCShareableContent *, NSError *) = ^(SCShareableContent *content, NSError *error) {
        dispatch_async(dispatch_get_main_queue(), ^{
            self.scanning = NO;
            if (self->closed || self.stream) return;
            if (error) { @synchronized (self) { self->failure = error.code ?: -1; } return; }
            NSMutableArray *offers = [NSMutableArray array], *windows = [NSMutableArray array];
            for (SCWindow *window in content.windows) {
                if (window.owningApplication.processID != self.owner.processIdentifier ||
                    window.windowLayer != 0 || window.frame.size.width < 200 || window.frame.size.height < 120) continue;
                [windows addObject:window];
                [offers addObject:@[@(window.windowID), window.title ?: @"",
                                   @((int)window.frame.size.width), @((int)window.frame.size.height)]];
            }
            self.candidates = windows;
            self.listing = [[NSString alloc] initWithData:[NSJSONSerialization dataWithJSONObject:offers options:0 error:nil]
                                                encoding:NSUTF8StringEncoding];
        });
    };
    if (self.url) {
        [SCShareableContent getShareableContentExcludingDesktopWindows:YES onScreenWindowsOnly:NO completionHandler:done];
    } else if (@available(macOS 14.4, *)) {
        [SCShareableContent getCurrentProcessShareableContentWithCompletionHandler:done];
    } else {
        failure = -1;
    }
}

- (BOOL)start:(CGWindowID)number {
    if (self.stream || self.owner.terminated) return NO;
    for (SCWindow *window in self.candidates) {
        if (window.windowID != number) continue;
        CGRect frame = windowBounds(number, self.owner.processIdentifier);
        if (CGRectIsEmpty(frame)) return NO;
        self.source = window;
        self.original = frame;
        SCContentFilter *filter = [[SCContentFilter alloc] initWithDesktopIndependentWindow:window];
        SCStreamConfiguration *config = [SCStreamConfiguration new];
        CGFloat scale = MIN(2, MAX(1, filter.pointPixelScale));
        scale = MIN(scale, MIN(3200 / frame.size.width, 2160 / frame.size.height));
        config.width = 2 * (size_t)round(frame.size.width * scale / 2);
        config.height = 2 * (size_t)round(frame.size.height * scale / 2);
        self.pixels = CGSizeMake(config.width, config.height);
        config.pixelFormat = kCVPixelFormatType_32BGRA;
        config.minimumFrameInterval = CMTimeMake(1, 60);
        config.queueDepth = 3;
        config.showsCursor = NO;
        config.capturesAudio = NO;
        config.ignoreShadowsSingleWindow = YES;
        config.scalesToFit = YES;
        config.preservesAspectRatio = NO;
        self.stream = [[SCStream alloc] initWithFilter:filter configuration:config delegate:self];
        NSError *error = nil;
        if (![self.stream addStreamOutput:self type:SCStreamOutputTypeScreen
                       sampleHandlerQueue:dispatch_queue_create("hsd.carplay.frames", DISPATCH_QUEUE_SERIAL) error:&error]) {
            failure = error.code ?: -1;
            return NO;
        }
        [self.stream startCaptureWithCompletionHandler:^(NSError *err) {
            if (err) @synchronized (self) { self->failure = err.code ?: -1; }
        }];
        return YES;
    }
    return NO;
}
@end

#define SESSION ((__bridge HSDWindow *)handle)

int hsd_access(int request) {
    if (request == 1) CGRequestScreenCaptureAccess();
    if (request == 2) AXIsProcessTrustedWithOptions((__bridge CFDictionaryRef)@{
        (__bridge NSString *)kAXTrustedCheckOptionPrompt: @YES});
    return (CGPreflightScreenCaptureAccess() ? 1 : 0) | (AXIsProcessTrusted() ? 2 : 0);
}

void *hsd_create(const char *appPath) {
    HSDWindow *session = [HSDWindow new];
    if (appPath) session.url = [NSURL fileURLWithPath:@(appPath)].URLByResolvingSymlinksInPath;
    return (void *)CFBridgingRetain(session);
}

void hsd_close(void *handle) {
    HSDWindow *session = CFBridgingRelease(handle);
    [session finish];
}

const char *hsd_scan(void *handle) {
    [SESSION scan];
    return SESSION.listing.UTF8String;
}

int hsd_menu(void *handle) {
    HSDWindow *session = SESSION;
    return session.url && session.owner && !session.owner.terminated && AXIsProcessTrusted()
        && pressCarPlayMenu(session.owner.processIdentifier);
}

int hsd_start(void *handle, unsigned number, int *width, int *height) {
    if (![SESSION start:number]) return 0;
    *width = SESSION.pixels.width;
    *height = SESSION.pixels.height;
    return 1;
}

int hsd_read(void *handle, void *target, int width, int height, int stride) {
    HSDWindow *session = SESSION;
    CVPixelBufferRef buffer;
    @synchronized (session) {
        if (session->failure) return (int)-labs(session->failure);
        if (!target || !session->latest) return 0;
        buffer = session->latest;
        session->latest = NULL;
    }
    int result = -2;
    if (CVPixelBufferGetWidth(buffer) == width && CVPixelBufferGetHeight(buffer) == height &&
        stride >= width * 4 && CVPixelBufferLockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly) == kCVReturnSuccess) {
        size_t pitch = CVPixelBufferGetBytesPerRow(buffer);
        uint8_t *base = CVPixelBufferGetBaseAddress(buffer);
        for (int row = 0; row < height; row++)
            memcpy((uint8_t *)target + row * stride, base + row * pitch, width * 4);
        CVPixelBufferUnlockBaseAddress(buffer, kCVPixelBufferLock_ReadOnly);
        result = 1;
    }
    CVPixelBufferRelease(buffer);
    return result;
}

// Keep the Apple window live and covered. A minimized source stops delivering frames.
// If the user moves it independently, yield control instead of fighting their changes.
int hsd_place(void *handle, int x, int y, int width, int height) {
    HSDWindow *session = SESSION;
    if (session.owner.terminated) return -1;
    CGRect frame = windowBounds(session.source.windowID, session.owner.processIdentifier);
    if (CGRectIsEmpty(frame)) return -1;
    if (!session.presented && session.url && session.owner.active) [NSApp activateIgnoringOtherApps:YES];
    session.presented = YES;
    if (!session.url || !AXIsProcessTrusted()) return 0;
    if (!session.axWindow && CGRectIsEmpty(session.placed) && session.matchAttempts++ < 5) {
        session.axWindow = matchingWindow(session.source, frame);
        session.original = frame;
    }
    if (!session.axWindow) return 0;
    AXUIElementRef window = (__bridge AXUIElementRef)session.axWindow;
    if (!CGRectIsEmpty(session.placed) && !CGRectEqualToRect(session.placed, frame)) {
        session.axWindow = nil;
        return 0;
    }
    CGRect hostFrame = CGRectMake(x, y, width, height);
    if (CGRectEqualToRect(session.lastHostFrame, hostFrame)) return CGRectContainsRect(hostFrame, frame);
    session.lastHostFrame = hostFrame;
    CGRect target = session.original;
    CGFloat scale = MIN(1, MIN(width / target.size.width, height / target.size.height));
    target.size.width = floor(scale * target.size.width);
    target.size.height = floor(scale * target.size.height);
    target.origin = CGPointMake(x + floor((width - target.size.width) / 2),
                                y + floor((height - target.size.height) / 2));
    setBounds(window, frame, target);
    session.placed = axBounds(window);
    // The titlebar controls sit at its vertical center. Leave borderless
    // windows untouched, and let the user override this initial crop in HSD.
    id close = attribute(window, kAXCloseButtonAttribute);
    if (close && !CGRectIsEmpty(session.placed)) {
        CGRect button = axBounds((__bridge AXUIElementRef)close);
        CGFloat top = 2 * (CGRectGetMidY(button) - session.placed.origin.y);
        if (CGRectContainsRect(session.placed, button) && top >= 18 && top <= 80)
            session.titleFraction = top / session.placed.size.height;
    }
    return CGRectContainsRect(hostFrame, session.placed);
}

double hsd_title_fraction(void *handle) {
    return SESSION.titleFraction;
}

int hsd_mouse(void *handle, int phase, double u, double v) {
    HSDWindow *session = SESSION;
    if (!session.stream || session.owner.terminated || phase < 0 || phase > 2 ||
        !(u >= 0 && u <= 1 && v >= 0 && v <= 1)) return 0;
    if (session.url && !AXIsProcessTrusted()) return 0;
    pid_t pid = session.owner.processIdentifier;
    CGWindowID number = session.source.windowID;
    CGRect frame = windowBounds(number, pid);
    if (CGRectIsEmpty(frame)) return 0;
    CGFloat dx = MIN(frame.size.width - 1, u * frame.size.width);
    CGFloat dy = MIN(frame.size.height - 1, v * frame.size.height);
    // AppKit doesn't know the frame of a foreign window in this process.
    // It flips y from the primary screen for these events. The origin is still window-local.
    CGFloat height = session.url ? NSScreen.screens.firstObject.frame.size.height : frame.size.height;
    NSEventType types[] = {NSEventTypeLeftMouseDown, NSEventTypeLeftMouseDragged, NSEventTypeLeftMouseUp};
    if (phase == 0) {
        session.eventNumber++;
        [session beginClick];
    }
    NSEvent *event = [NSEvent mouseEventWithType:types[phase]
                                      location:NSMakePoint(dx, height - dy) modifierFlags:0
                                     timestamp:NSProcessInfo.processInfo.systemUptime windowNumber:number
                                       context:nil eventNumber:session.eventNumber clickCount:1 pressure:phase == 2 ? 0 : 1];
    if (!event.CGEvent) { [session endClick]; return 0; }
    CGEventPostToPid(pid, event.CGEvent);
    if (phase != 1 && session.host) {
        NSInteger gesture = session.eventNumber;
        // An interrupted gesture must not leave the host floating over other apps.
        int64_t delay = phase == 2 ? 50 * NSEC_PER_MSEC : 3 * NSEC_PER_SEC;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, delay), dispatch_get_main_queue(), ^{
            if (session.eventNumber == gesture && (phase == 2 || !(NSEvent.pressedMouseButtons & 1)))
                [session endClick];
        });
    }
    return 1;
}

// Only NSViews belonging to this process can be used by the local fixture.
unsigned hsd_own_window(void *view) {
    return (unsigned)((__bridge NSView *)view).window.windowNumber;
}
