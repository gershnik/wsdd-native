// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#include "http_request.h"

using namespace sysstr;
using namespace std::literals;

class HttpRequest::CommaList {
public:
    class iterator {
    public:
        using iterator_category = std::forward_iterator_tag;
        using value_type = std::string_view;
        using difference_type = ptrdiff_t;
        using pointer = void;
        using reference = std::string_view;
    public:
        iterator(std::string_view str):
            m_current(locateStart(str.begin(), str.end())),
            m_currentEnd(locateEnd(m_current, str.end())),
            m_last(str.end())
        {}

        auto operator*() const -> std::string_view
            { return {m_current, m_currentEnd}; }
        auto operator++() -> iterator & { 
            m_current = locateStart(m_currentEnd, m_last);
            m_currentEnd = locateEnd(m_current, m_last);
            return *this; 
        }
        auto operator++(int) -> iterator { 
            iterator ret(*this); 
            ++*this;
            return ret;
        }

        friend auto operator==(const iterator & lhs, const iterator & rhs) -> bool = default;

        friend auto operator==(const iterator & lhs, nullptr_t) -> bool 
            { return lhs.m_current == lhs.m_last; }
        friend auto operator==(nullptr_t, const iterator & rhs) -> bool 
            { return rhs.m_current == rhs.m_last; }

    private:
        static auto locateStart(const char * first, const char * last) -> const char * {
            return std::find_if(first, last, [](char c) { return c != ' ' && c != '\t' && c != ','; });
        }
        static auto locateEnd(const char * first, const char * last) -> const char * {
            auto comma = std::find(first, last, ',');
            return std::find_if(std::reverse_iterator(comma), std::reverse_iterator(first), 
                                [](char c) {return c != ' ' && c != '\t'; }).base();
        }
    private:
        const char * m_current;
        const char * m_currentEnd;
        const char * m_last;
    };

    using const_iterator = iterator;
public:
    CommaList(std::string_view str): m_str(str)
    {}

    auto begin() const
        { return iterator(m_str); }
    auto end() const
        { return nullptr; }
    auto cbegin() const
        { return iterator(m_str); }
    auto cend() const
        { return nullptr; }
private:
    std::string_view m_str;
};

bool HttpRequest::addHeader(const std::string & name, const std::string & value) {
    if (compareTokens(name, "Content-Length"sv) == std::weak_ordering::equivalent) {
        size_t val;
        auto first = value.data();
        auto last = first + value.size();
        auto res = std::from_chars(first, last, val);
        if (res.ec != std::errc() || res.ptr != last) {
            return false;
        }
        contentLength = val;
        return true;
    }

    if (compareTokens(name, "Transfer-Encoding"sv) == std::weak_ordering::equivalent) {
        return false;
    }

    if (compareTokens(name, "Content-Type"sv) == std::weak_ordering::equivalent) {
        contentType = value;
        return true;
    }

    if (compareTokens(name, "Connection"sv) == std::weak_ordering::equivalent) {
        for(auto item: CommaList(value)) {
            if (compareTokens(item, "close"sv) == std::weak_ordering::equivalent)
                m_hasClose = true;
            else if (compareTokens(item, "keep-alive"sv) == std::weak_ordering::equivalent)
                m_hasKeepAlive = true;
        }

        return true;
    }

    return true;
}


// auto HttpRequest::getContentType() const -> Outcome<std::optional<std::vector<sys_string>>> {
//     auto maybeVal = getUniqueHeader(S("Content-Type"));
//     if (!maybeVal)
//         return maybeVal.assume_error();
    
//     auto val = maybeVal.assume_value();

//     if (!val)
//         return std::nullopt;
//     std::vector<sys_string> ret;
//     val->split(std::back_inserter(ret), S("; "));
//     return ret;
// }


