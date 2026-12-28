USER_TOP = PANDOC_WRITER_OPTIONS["variables"]["USER_TOP"]

function Header(element)
    identifier = tostring(USER_TOP .. "_" .. element.identifier)
    element.identifier = identifier
    return element
end

function Link(element)
    -- element.classes = {uri} for http(s) links, but is {} for pretty links and heading links
    -- also need to check if target starts with '#'
    local empty_classes = next(element.classes) == nil
    local starts_with_hash = tostring(element.target):find("^#") ~= nil

    if (not empty_classes) or (not starts_with_hash) then
        return element
    end

    -- form the identifier - need to move the original '#' from the target to the start of the string
    local target = tostring("#" .. USER_TOP .. "_" .. string.gsub(element.target, "^#", ""))
    element.target = target
    return element
end