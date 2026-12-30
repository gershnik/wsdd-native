// Copyright (c) 2022, Eugene Gershnik
// SPDX-License-Identifier: BSD-3-Clause

#ifndef HEADER_HTTP_REQUEST_H_INCLUDED
#define HEADER_HTTP_REQUEST_H_INCLUDED

#include "util.h"

class HttpRequest {
public:
    std::string method;
    std::string uri;
    unsigned versionMajor;
    unsigned versionMinor;
    std::optional<size_t> contentLength;
    std::optional<std::string> contentType;
    
    auto getShouldClose() const -> bool {
        if (m_hasClose)
            return true;

        if (this->versionMajor == 1 && this->versionMinor == 0) {
            return !m_hasKeepAlive;
        }
            
        return false;
    }

public:
    bool addHeader(const std::string & name, const std::string & value);

    static std::weak_ordering compareTokens(std::string_view lhs, std::string_view rhs) {
        //std::lexicographical_compare_three_way is not universally available

        auto lhsSize = lhs.size();
        auto rhsSize = rhs.size();
        auto minSize = std::min(lhsSize, rhsSize);

        for (size_t i = 0; i < minSize; ++i) {
            auto a = lhs[i];
            auto b = rhs[i];
            a = (a >= 'A' && a <= 'Z') ? char(a - 'A' + 'a') : a;
            b = (b >= 'A' && b <= 'Z') ? char(b - 'A' + 'a') : b;
            if (auto res = a <=> b; res != 0)
                return res;
        }

        return lhsSize <=> rhsSize;
    }
private:
    class CommaList;

private:
    bool m_hasKeepAlive = false;
    bool m_hasClose = false;
};

class ContentTypeParser {
public:
    class ParamIterator {
        friend ContentTypeParser;
    public:
        using iterator_category = std::forward_iterator_tag;
        using value_type = std::pair<std::string_view, std::string_view>;
        using difference_type = ptrdiff_t;
        using pointer = void;
        using reference = std::pair<std::string_view, std::string_view>;
    public:
        ParamIterator():
            m_current(nullptr),
            m_equals(nullptr),
            m_currentEnd(nullptr),
            m_last(nullptr),
            m_currentValue{}
        {}

        auto operator*() const -> value_type { 
            return {
                make_string_view(m_current, m_equals),
                m_currentValue
            }; 
        }
        auto operator++() -> ParamIterator & { 
            next();
            return *this; 
        }
        auto operator++(int) -> ParamIterator { 
            ParamIterator ret(*this); 
            ++*this;
            return ret;
        }

        friend auto operator==(const ParamIterator & lhs, const ParamIterator & rhs) -> bool = default;

        friend auto operator==(const ParamIterator & lhs, std::nullptr_t) -> bool 
            { return lhs.m_current == lhs.m_last; }
        friend auto operator==(std::nullptr_t, const ParamIterator & rhs) -> bool 
            { return rhs.m_current == rhs.m_last; }

    private:
        ParamIterator(const char * first, const char * last):
            m_currentEnd(first),
            m_last(last)
        {
            next();
        }

        void next() {
            m_currentValue.clear();
            m_current = std::find_if(m_currentEnd, m_last, [](char c) { 
                return c != ' ' && c != '\t' && c != ';'; 
            });
            
            m_equals = std::find_if(m_current, m_last, [](char c) { 
                return c == '=' || c == ' ' || c == '\t' || c == ';'; 
            });
            
            if (m_equals == m_last) {
                m_currentEnd = m_last;
                return;
            }
            if (*m_equals != '=') {
                m_currentEnd = m_equals + 1;
                return;
            }

            m_currentEnd = parseValue(m_equals + 1, m_last);
        }

        auto parseValue(const char * first, const char * last) -> const char * {
            if (first == last)
                return last;
            bool quoted = false;
            if (*first == '"') {
                quoted = true;
                ++first;
            }
            bool in_escape = false;
            for( ; first != last; ++first) {
                char c = *first;
                if (in_escape) {
                    m_currentValue += c;
                    in_escape = false;
                    continue;
                }
                if (quoted) {
                    if (c == '"')
                        return ++first;
                } else {
                    if (c == ' '  || c == '\t' || c == ';')
                        return first;
                }
                if (c == '\\')
                    in_escape = true;
                else
                    m_currentValue += c;
            }
            return last;
        }
    private:
        const char * m_current;
        const char * m_equals;
        const char * m_currentEnd;
        const char * m_last;
        std::string m_currentValue;
    };
public:
    ContentTypeParser(std::string_view src): m_src(src) {
        auto last = src.end();
        m_typeEnd = std::find_if(m_src.begin(), last, [](char c) {
            return c == '/' || c == ' ' || c == '\t' || c == ';';
        });
        if (m_typeEnd == last) {
            m_subTypeEnd = last;
            m_paramsStart = last;
            return;
        }
        if (*m_typeEnd != '/') {
            m_subTypeEnd = m_typeEnd;
        } else {
            m_subTypeEnd = std::find_if(m_typeEnd + 1, last, [](char c) {
                return c == ' ' || c == '\t' || c == ';';
            });
        }
        m_paramsStart = m_subTypeEnd;
    }

    std::string_view type() const {
        return make_string_view(m_src.begin(), m_typeEnd);
    }
    std::string_view subType() const {
        if (m_typeEnd == m_subTypeEnd)
            return {};
        return make_string_view(m_typeEnd + 1, m_subTypeEnd);
    }
    std::string_view fullType() const {
        return make_string_view(m_src.begin(), m_subTypeEnd);
    }

    class ParamsView {
        friend ContentTypeParser;
    public:
        ParamsView() = default;

        ParamIterator begin() const
            { return ParamIterator(m_first, m_last); }
        ParamIterator end() const
            { return ParamIterator(m_last, m_last); }
    private:
        ParamsView(const char * first, const char * last): m_first(first), m_last(last) {}
    private:
        const char * m_first = nullptr;
        const char * m_last = nullptr;
    };

    ParamsView params() const
        { return ParamsView(m_paramsStart, m_src.end()); };
private:
    std::string_view m_src;
    const char * m_typeEnd;
    const char * m_subTypeEnd;
    const char * m_paramsStart;
};


#endif 

