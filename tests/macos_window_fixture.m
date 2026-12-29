// Isolated AppKit test target for macos_process_check.py. No special first-click handling.
#import <AppKit/AppKit.h>

@interface Pad : NSView
@property int taps;
@end

@implementation Pad
- (BOOL)isFlipped { return YES; }
- (void)drawRect:(NSRect)dirty {
    [[NSColor colorWithSRGBRed:0.14 green:0.27 blue:.34 alpha:1] setFill];
    NSRectFill(self.bounds);
    [@"HSD · Тестовое окно другого процесса" drawAtPoint:NSMakePoint(30,40)
        withAttributes:@{NSFontAttributeName:[NSFont boldSystemFontOfSize:22], NSForegroundColorAttributeName:NSColor.whiteColor}];
    [[NSString stringWithFormat:@"Получено нажатий    %d", self.taps] drawAtPoint:NSMakePoint(30,92)
        withAttributes:@{NSFontAttributeName:[NSFont systemFontOfSize:20], NSForegroundColorAttributeName:NSColor.whiteColor}];
}
- (void)logEvent:(NSEvent *)event tag:(const char *)tag {
    printf("%s %.1f %.1f active=%d\n", tag, event.locationInWindow.x,
            self.window.frame.size.height - event.locationInWindow.y, NSApp.isActive);
    fflush(stdout);
}
- (void)mouseDown:(NSEvent *)e { [self logEvent:e tag:"down"]; }
- (void)mouseDragged:(NSEvent *)e { [self logEvent:e tag:"drag"]; }
- (void)mouseUp:(NSEvent *)e { self.taps++; [self setNeedsDisplay:YES]; [self logEvent:e tag:"up"]; }
@end

@interface Fixture : NSObject <NSApplicationDelegate, NSWindowDelegate>
@property NSWindow *list;
@property NSWindow *target;
@end
@implementation Fixture
- (NSWindow *)window:(NSString *)title frame:(NSRect)frame {
    NSWindow *w = [[NSWindow alloc] initWithContentRect:frame
        styleMask:NSWindowStyleMaskTitled|NSWindowStyleMaskClosable|NSWindowStyleMaskResizable
        backing:NSBackingStoreBuffered defer:NO];
    w.title = title;
    w.releasedWhenClosed = NO;
    w.delegate = self;
    return w;
}
- (void)openPad:(id)sender {
    printf("opened\n");
    self.target = [self window:@"CarPlay · HSD Fixture" frame:NSMakeRect(32,100,900,450)];
    self.target.contentView = [[Pad alloc] initWithFrame:self.target.contentView.bounds];
    [self.target orderBack:nil];
    [self printBounds];
}
- (void)printBounds {
    NSRect frame = self.target.frame;
    printf("frame %.0f %.0f %.0f %.0f\n",frame.origin.x,frame.origin.y,frame.size.width,frame.size.height);
    fflush(stdout);
}
- (void)windowDidMove:(NSNotification *)n { if(n.object == self.target) [self printBounds]; }
- (void)windowDidResize:(NSNotification *)n { if(n.object == self.target) [self printBounds]; }
- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    NSMenu *bar = [NSMenu new];
    NSMenuItem *app = [bar addItemWithTitle:@"HSD test" action:nil keyEquivalent:@""];
    app.submenu = [[NSMenu alloc] initWithTitle:@"HSD test"];
    [app.submenu addItemWithTitle:@"Quit" action:@selector(terminate:) keyEquivalent:@"q"];
    NSMenuItem *device = [bar addItemWithTitle:@"Device" action:nil keyEquivalent:@""];
    device.submenu = [[NSMenu alloc] initWithTitle:@"Device"];
    NSMenuItem *item = [device.submenu addItemWithTitle:@"CarPlay Simulator" action:@selector(openPad:) keyEquivalent:@""];
    item.target = self;
    NSApp.mainMenu = bar;
    self.list = [self window:@"Devices · HSD Fixture" frame:NSMakeRect(260,240,450,270)];
    [self.list orderBack:nil];
    printf("ready\n");
    fflush(stdout);
    [NSTimer scheduledTimerWithTimeInterval:24 repeats:NO block:^(NSTimer *t){ [NSApp terminate:nil]; }];
}
@end

int main(void) {
    @autoreleasepool {
        [NSApplication sharedApplication];
        [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
        Fixture *controller = [Fixture new];
        NSApp.delegate = controller;
        [NSApp run];
    }
}
