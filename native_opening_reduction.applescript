-- Launch Services sends "open" for the private notification packet. Clicking
-- Show in Notification Center starts the applet again with the run handler.
on run
    open location "http://127.0.0.1:8765/opening-reduction"
end run

on open packetFiles
    repeat with fileRef in packetFiles
        set packetFile to contents of fileRef
        if (name of (info for packetFile)) is "notification.hengshi-reduction" then
            set packet to paragraphs of (read packetFile as «class utf8»)
            if (count of packet) is 6 and item 1 of packet is "HENGSHI_OPENING_REDUCTION" then
                set heading to item 2 of packet
                set caption to item 3 of packet
                set content to (item 4 of packet) & linefeed & (item 5 of packet)
                if item 6 of packet is "sound" then
                    display notification content with title heading subtitle caption sound name "Glass"
                else
                    display notification content with title heading subtitle caption
                end if
                set receipt to open for access packetFile with write permission
                try
                    set eof receipt to 0
                    write "submitted" to receipt as «class utf8»
                    close access receipt
                on error messageText number errorNumber
                    close access receipt
                    error messageText number errorNumber
                end try
            end if
        end if
    end repeat
end open
